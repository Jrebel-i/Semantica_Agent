"""Recognize aggregate evidence and validate bounded executable dataset syntax."""

import re
import unicodedata

import sqlglot
from sqlglot import exp

from semantica_agent.modules.semantics.scoped import (
    DIALECTS,
    _is_zero_literal,
    _parse_dataset_metric_expression,
    parse,
)
from semantica_agent.semantic_audit.grounding import (
    split_top_level_assignment as split_top_level_assignment,
)

_AGGREGATE = re.compile(r"(?<![a-z0-9_])(?:SUM|COUNT|AVG|MIN|MAX)\s*\(", re.I)
_ASCII_AGGREGATE = re.compile(
    r"(?<![a-z0-9_])(?:SUM|COUNT|AVG|MIN|MAX)[ \t\r\n]*\(", re.I | re.ASCII
)
_ROOTS = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
_ARITHMETIC = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.Div: "/"}
_COMPARISONS = {exp.EQ: "=", exp.NEQ: "<>", exp.LT: "<", exp.LTE: "<=", exp.GT: ">", exp.GTE: ">="}
_TOKEN = re.compile(r"'(?:''|[^'\\])*'|[a-zA-Z_]\w*|\d+(?:\.\d+)?|<>|!=|<=|>=|\S", re.ASCII)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DATASET_SYMBOL = re.compile(r"[0-9]+(?:\.[0-9]+)?|<>|!=|<=|>=|[(),.+*/=<>-]")
_MAX_DEPTH = 32
_MAX_NODES = 256


def _has_invisible_format(text: str) -> bool:
    return any(unicodedata.category(ch) in ("Cf", "Cc") and ch not in "\t\r\n" for ch in text)


def is_bare_aggregate(node: exp.Expression | None) -> bool:
    """Recognize a single unqualified aggregate, excluding conditional and multi-input calls."""
    return (
        node is not None
        and type(node) in _ROOTS
        and isinstance(node.this, exp.Column)
        and list(node.iter_expressions()) == [node.this]
        and not any(part.comments for part in node.walk())
    )


def _visible(ch: str) -> bool:
    return ch.isspace() or unicodedata.category(ch) not in ("Cf", "Cc")


def _aggregate_probe(expression: str) -> tuple[str, str]:
    text = unicodedata.normalize("NFKC", expression)
    if "(" not in text:
        return text, ""
    return text, text if text.isprintable() else "".join(filter(_visible, text))


def looks_like_aggregate(expression: str) -> bool:
    return bool(_AGGREGATE.search(_aggregate_probe(expression)[1]))


def aggregate_in_prose(expression: str) -> str | None:
    """Expose aggregate heads for evidence scanning only. Keep identifiers and line breaks."""
    text, probe = _aggregate_probe(expression)
    if not probe:
        return None
    offsets = (
        range(len(text)) if text == probe else [i for i, ch in enumerate(text) if _visible(ch)]
    )
    parts = []
    cursor = 0
    for match in _AGGREGATE.finditer(probe):
        start = offsets[match.start()]
        parts.append(text[cursor:start])
        if start and text[start - 1].isalnum():  # e.g. 按SUM(金额)统计
            parts.append(" ")
        parts.append(match[0])
        cursor = offsets[match.end() - 1] + 1
    return "".join(parts) + text[cursor:] if parts else None


class _Aggregate:
    """Consume the source alongside the AST. SQLGlot can insert THEN or drop a final comma."""

    def __init__(self, tokens, *, allow_nonzero_else: bool = False, require_ascii: bool = False):
        self.tokens = iter(tokens)
        self.current = next(self.tokens, None)
        self.columns = set()
        self.allow_nonzero_else = allow_nonzero_else
        self.require_ascii = require_ascii

    def take(self, expected):
        if self.current != expected:
            raise ValueError
        self.current = next(self.tokens, None)

    def literal(self, node):
        if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
            self.take("-")
            node = node.this
        if not isinstance(node, exp.Literal):
            raise ValueError
        self.take(node.sql())

    def zero(self, node):
        if not _is_zero_literal(node):
            raise ValueError
        self.literal(node)

    def case(self, node):
        if node.this is not None or not node.args.get("ifs"):
            raise ValueError
        self.take("CASE")
        for branch in node.args["ifs"]:
            if not isinstance(branch, exp.If):
                raise ValueError
            self.take("WHEN")
            self.predicate(branch.this)
            self.take("THEN")
            self.value(branch.args.get("true"))
        self.take("ELSE")
        if self.allow_nonzero_else:
            self.value(node.args.get("default"))
        else:
            self.zero(node.args.get("default"))
        self.take("END")

    def value(self, node, *, outer=False):
        if outer and type(node) in _ROOTS:
            self.aggregate(node)
        elif outer and isinstance(node, exp.Round):
            self.take("ROUND")
            self.take("(")
            self.value(node.this, outer=True)
            if (precision := node.args.get("decimals")) is not None:
                if not (
                    isinstance(precision, exp.Literal)
                    and precision.is_number
                    and re.fullmatch(r"\d+", precision.this)
                ):
                    raise ValueError
                self.take(",")
                self.literal(precision)
            self.take(")")
        elif not outer and isinstance(node, exp.Column):
            parts = []
            for part in node.parts:
                if (
                    not isinstance(part, exp.Identifier)
                    or part.quoted
                    or (self.require_ascii and not _IDENTIFIER.fullmatch(part.name))
                ):
                    raise ValueError
                if parts:
                    self.take(".")
                self.take(part.name.upper())
                parts.append(part.name.casefold())
            self.columns.add(".".join(parts))
        elif isinstance(node, exp.Literal) and node.is_number:
            self.literal(node)
        elif not outer and isinstance(node, exp.Case):
            self.case(node)
        elif isinstance(node, (exp.Nullif, exp.Coalesce)):
            self.take(node.key.upper())
            self.take("(")
            self.value(node.this, outer=outer)
            self.take(",")
            if isinstance(node, exp.Nullif) and not node.expressions:
                self.zero(node.expression)
            elif isinstance(node, exp.Coalesce) and len(node.expressions) == 1:
                self.zero(node.expressions[0])
            else:
                raise ValueError
            self.take(")")
        elif type(node) in _ARITHMETIC:
            self.value(node.this, outer=outer)
            self.take(_ARITHMETIC[type(node)])
            self.value(node.expression, outer=outer)
        elif isinstance(node, exp.Neg):
            self.take("-")
            self.value(node.this, outer=outer)
        elif isinstance(node, exp.Paren):
            self.take("(")
            self.value(node.this, outer=outer)
            self.take(")")
        else:
            raise ValueError

    def comparison_value(self, node):
        if isinstance(node, exp.Literal):
            self.literal(node)
        else:
            self.value(node)

    def predicate(self, node):
        if isinstance(node, exp.Paren):
            self.take("(")
            self.predicate(node.this)
            self.take(")")
        elif isinstance(node, (exp.And, exp.Or)):
            self.predicate(node.this)
            self.take(node.key.upper())
            self.predicate(node.expression)
        elif isinstance(node, exp.Not) and self.current == "NOT":
            self.take("NOT")
            self.predicate(node.this)
        elif type(node) in _COMPARISONS:
            self.comparison_value(node.this)
            self.take(_COMPARISONS[type(node)])
            self.comparison_value(node.expression)
        else:
            negated = isinstance(node, exp.Not)
            member = node.this if negated else node
            if isinstance(member, exp.Is) and isinstance(member.expression, exp.Null):
                self.value(member.this)
                self.take("IS")
                if negated or member.args.get("negate"):
                    self.take("NOT")
                self.take("NULL")
                return
            if not isinstance(member, exp.In) or not member.expressions:
                raise ValueError
            self.value(member.this)
            if negated:
                self.take("NOT")
            self.take("IN")
            self.take("(")
            for i, literal in enumerate(member.expressions):
                if i:
                    self.take(",")
                self.literal(literal)
            self.take(")")

    def aggregate(self, root):
        if type(root) not in _ROOTS:
            raise ValueError
        self.take(root.key.upper())
        self.take("(")
        argument = root.this
        if isinstance(argument, exp.Distinct):
            self.take("DISTINCT")
            (argument,) = argument.expressions
        if isinstance(argument, exp.Case):
            self.case(argument)
        else:
            self.value(argument)
        self.take(")")

    def check_outer(self, root: exp.Expression) -> frozenset[str]:
        self.value(root, outer=True)
        if self.current is not None or not self.columns:
            raise ValueError
        if any(branch.find(exp.Column) is None for branch in root.find_all(*_ROOTS)):
            raise ValueError
        return frozenset(self.columns)

    def check(self, root):
        self.aggregate(root)
        if self.current is not None or not self.columns:
            raise ValueError
        return frozenset(self.columns)


def expression_tokens(expression: str) -> list[str]:
    return [
        t if t.startswith("'") else "<>" if t == "!=" else t.upper()
        for t in _TOKEN.findall(expression)
    ]


def _bounded_dataset_tokens(expression):
    if (
        len(expression) > 2000
        or any(not ch.isascii() and ch.isspace() for ch in expression)
        or "\u2800" in expression
        or _has_invisible_format(expression)
    ):
        raise ValueError
    tokens = []
    depth = 0
    for token in _TOKEN.findall(expression):
        if _IDENTIFIER.fullmatch(token):
            token = token.upper()
        elif token == "!=":
            token = "<>"
        elif not token.startswith("'") and not _DATASET_SYMBOL.fullmatch(token):
            raise ValueError
        tokens.append(token)
        depth += (token == "(") - (token == ")")
        if not 0 <= depth <= _MAX_DEPTH or token in (";", "'"):
            raise ValueError
    if depth:
        raise ValueError
    return tokens


def _check_dataset_operands(tokens, root, *, executable):
    nodes = 0
    for current in root.walk():
        nodes += 1
        if nodes >= _MAX_NODES or current.depth > _MAX_DEPTH:
            raise ValueError
    checker = _Aggregate(tokens, allow_nonzero_else=False, require_ascii=executable)
    if executable:
        return checker.check_outer(root)
    checker.value(root, outer=True)
    if checker.current is not None or not checker.columns:
        raise ValueError
    return frozenset(checker.columns)


def dataset_operands(expression, root):
    return _check_dataset_operands(_bounded_dataset_tokens(expression), root, executable=False)


def _aggregate_operands(
    expression: str, *, allow_nonzero_else: bool, allow_outer: bool = False
) -> frozenset[str]:
    probe = _ASCII_AGGREGATE.search if allow_outer else _ASCII_AGGREGATE.match
    if len(expression) > 2000 or not probe(expression.lstrip(" \t\r\n")):
        return frozenset()
    if any(not ch.isascii() and ch.isspace() for ch in expression) or _has_invisible_format(
        expression
    ):
        return frozenset()
    if (
        allow_outer
        and not expression.isascii()
        and any(
            not token.isascii() and not token.startswith("'")
            for token in _TOKEN.findall(expression)
        )
    ):
        return frozenset()
    tokens = expression_tokens(expression)
    depth = 0
    for token in tokens:
        depth += (token == "(") - (token == ")")
        if not 0 <= depth <= _MAX_DEPTH or token in (";", "'"):
            return frozenset()
    if depth:
        return frozenset()
    previous = None
    try:
        for dialect in DIALECTS:
            root = parse(expression, dialect, "formula")
            # Compare operator structure without dialect-specific division flags.
            shape = []
            for node in root.walk():
                if len(shape) >= _MAX_NODES or node.depth > _MAX_DEPTH:
                    return frozenset()
                shape.append((type(node), node.arg_key))
            checker = _Aggregate(tokens, allow_nonzero_else=allow_nonzero_else)
            columns = checker.check_outer(root) if allow_outer else checker.check(root)
            if previous is not None and previous != (shape, columns):
                return frozenset()
            previous = shape, columns
    except (ValueError, RecursionError, OverflowError, sqlglot.errors.ParseError):
        return frozenset()
    return previous[1] if previous is not None else frozenset()


def aggregate_operands(expression: str) -> frozenset[str]:
    """Return exact column identities, or an empty set for unsupported or ambiguous SQL."""
    return _aggregate_operands(expression, allow_nonzero_else=False)


def verbatim_aggregate_operands(expression: str) -> frozenset[str]:
    """Return column identities for bounded Stage 2 aggregate evidence."""
    return _aggregate_operands(expression, allow_nonzero_else=True, allow_outer=True)


def parse_executable_dataset_expression(
    expression: str,
) -> tuple[exp.Expression, frozenset[str]] | None:
    """Return the unmodified Presto tree and physical operands after both dialect checks.

    Source binding and physical type proof require the pinned schema.
    """
    try:
        node, columns = _parse_dataset_metric_expression(
            expression, None, "formula", require_division_guard=True
        )
    except (ValueError, RecursionError, OverflowError, sqlglot.errors.SqlglotError):
        return None
    qualifiers = {name.rsplit(".", 1)[0] for name in columns if "." in name}
    longest = max(qualifiers, key=len, default="")
    if any(name != longest and not longest.endswith("." + name) for name in qualifiers):
        return None
    return node, columns


def executable_dataset_operands(expression: str) -> frozenset[str]:
    """Recognize strict aggregate branches with outer arithmetic and rounding."""
    parsed = parse_executable_dataset_expression(expression)
    return parsed[1] if parsed is not None else frozenset()


def valid_verbatim_aggregate(expression: str) -> bool:
    return bool(verbatim_aggregate_operands(expression))


def is_clean_preview_expression(expression: str) -> bool:
    """Return whether an expression is a bounded, dialect-stable dataset formula."""
    if not isinstance(expression, str):
        return False
    if aggregate_operands(expression):
        return True
    if len(expression) > 2000 or not expression.strip():
        return False
    if any(not ch.isascii() and ch.isspace() for ch in expression) or _has_invisible_format(
        expression
    ):
        return False
    tokens = expression_tokens(expression)
    depth = 0
    for token in tokens:
        depth += (token == "(") - (token == ")")
        if not 0 <= depth <= _MAX_DEPTH or token in (";", "'"):
            return False
    if depth:
        return False
    previous = None
    try:
        for dialect in DIALECTS:
            root = parse(expression, dialect, "formula")
            shape = []
            for node in root.walk():
                if len(shape) >= _MAX_NODES or node.depth > _MAX_DEPTH:
                    return False
                shape.append((type(node), node.arg_key))
            operands = dataset_operands(expression, root)
            if not operands:
                return False
            current = shape, operands
            if previous is not None and previous != current:
                return False
            previous = current
    except (ValueError, RecursionError, OverflowError, sqlglot.errors.ParseError):
        return False
    return previous is not None


def valid_aggregate(expression: str) -> bool:
    return bool(aggregate_operands(expression))


_SELECT_CLAUSES = (
    "from_",
    "where",
    "joins",
    "group",
    "having",
    "order",
    "limit",
    "offset",
    "qualify",
    "windows",
    "laterals",
    "with_",
)


def _select_continues(stmt: exp.Expression, chunk: str, *, comma: bool) -> bool:
    if not isinstance(stmt, exp.Query):
        return False
    if not isinstance(stmt, exp.Select):
        return True
    if comma or len(stmt.expressions) != 1 or any(stmt.args.get(k) for k in _SELECT_CLAUSES):
        return True
    only = stmt.expressions[0]
    if isinstance(only, exp.Alias):
        alias_name = only.alias
        explicit = bool(re.match(r"^(?:AS\b|[`\"])", chunk.lstrip(), re.I))
        return explicit or bool(alias_name and alias_name.isascii())
    return True


def _balanced_parens(text: str) -> bool:
    depth = 0
    in_quote = False
    for ch in text:
        if ch == "'":
            in_quote = not in_quote
        elif in_quote:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_quote


def continues_aggregate_sql(
    expression: str, tail: str, *, comma: bool = False, prefix_lines: bool = True
) -> bool:
    """Return True if tail (or any balanced line prefix) parses as SQL continuing SELECT."""
    if not expression or not tail:
        return False
    if len(tail) > 4000:
        return True
    lines = [line for line in tail.splitlines() if line.strip()]
    if not lines:
        return False
    if prefix_lines:
        candidates = []
        acc = []
        for line in lines:
            acc.append(line)
            chunk = "\n".join(acc)
            if _balanced_parens(chunk):
                candidates.append(chunk)
    else:
        candidates = ["\n".join(lines)]
    sep = ", " if comma else " "
    for chunk in candidates:
        sql = f"SELECT {expression}{sep}{chunk}"
        for dialect in DIALECTS:
            try:
                stmts = sqlglot.parse(sql, read=dialect)
            except Exception:
                continue
            if not stmts:
                continue
            if len(stmts) > 1 or _select_continues(stmts[0], chunk, comma=comma):
                return True
    return False
