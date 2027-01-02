"""Structural proofs for a single searched CASE in Doris SQL."""

import re
from dataclasses import dataclass
from itertools import pairwise

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType


@dataclass(frozen=True, slots=True)
class CaseSpec:
    """Keep SQL snapshots so a caller cannot mutate a shared sqlglot tree."""

    aggregate: str | None
    predicate_sql: str
    column: str
    operator: str
    members: frozenset[str]
    negated: bool
    then_expr: str
    else_expr: str

    def matches_predicate(self, text: str) -> bool:
        test = _parse(text)
        return test is not None and _same_test(self, test, complement=False)

    @property
    def predicate(self) -> exp.Expression:
        return sqlglot.parse_one(self.predicate_sql, read="doris")


@dataclass(frozen=True, slots=True)
class ConditionBranch:
    case_sql: str
    explicit_else: bool

    def matches(self, spec: CaseSpec) -> bool:
        case = _parse(self.case_sql)
        if not isinstance(case, exp.Case) or case.this is not None or len(case.args["ifs"]) != 1:
            return False
        branch = case.args["ifs"][0]
        then = branch.args.get("true")
        fallback = case.args.get("default")
        return (
            _same_test(spec, branch.this, complement=False)
            and then is not None
            and fallback is not None
            and then == _parse(spec.then_expr)
            and fallback == _parse(spec.else_expr)
            and _sql(then) == spec.then_expr
            and _sql(fallback) == spec.else_expr
        )


def valid_scalar_branch(node: exp.Expression | None) -> bool:
    return node is not None and not any(
        isinstance(item, (exp.Star, exp.Placeholder, exp.AtTimeZone))
        or (isinstance(item, (exp.Tuple, exp.Anonymous)) and not item.expressions)
        for item in node.walk()
    )


def case_markers(tokens, *, explicit_else=True):
    required = (TokenType.WHEN, TokenType.THEN, TokenType.ELSE, TokenType.END)
    markers = [t for t in tokens if t.token_type in required]
    if not explicit_else:
        required = (TokenType.WHEN, TokenType.THEN, TokenType.END)
    return markers if tuple(t.token_type for t in markers) == required else None


def _sql(node: exp.Expression) -> str:
    return node.sql(dialect="doris", unsupported_level=sqlglot.ErrorLevel.RAISE)


def _parse(text: str) -> exp.Expression | None:
    try:
        tokens = sqlglot.tokenize(text, read="doris")
        if not tokens or any(t.comments or t.token_type == TokenType.SEMICOLON for t in tokens):
            return None
        if any(
            (a.token_type == TokenType.L_PAREN and b.token_type == TokenType.COMMA)
            or (
                a.token_type == TokenType.COMMA
                and b.token_type in (TokenType.COMMA, TokenType.R_PAREN)
            )
            for a, b in pairwise(tokens)
        ):
            return None
        tree = sqlglot.parse_one(text, read="doris")
        if any(
            n.comments or isinstance(n, (exp.Alias, exp.Query, exp.Star, exp.AtTimeZone))
            for n in tree.walk()
        ):
            return None
        if case := tree.find(exp.Case):
            if not case_markers(tokens, explicit_else=case.args.get("default") is not None):
                return None
            if not valid_scalar_branch(case):
                return None
        # A generator can silently rewrite expressions even in strict mode.
        if sqlglot.parse_one(_sql(tree), read="doris") != tree:
            return None
    except sqlglot.errors.SqlglotError:
        return None
    return tree


def _literal(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) or (
        isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number
    )


def _test_parts(node: exp.Expression) -> tuple[str, str, frozenset[str], bool] | None:
    node = node.unnest()
    negative = isinstance(node, exp.Not)
    if negative:
        node = node.this.unnest()
    if not isinstance(node, (exp.In, exp.EQ, exp.NEQ)) or not isinstance(node.this, exp.Column):
        return None
    if isinstance(node, exp.In):
        if node.args.get("query") or node.args.get("unnest"):
            return None
        values = node.expressions
        operator = "IN"
    else:
        values = [node.expression]
        operator = "="
        negative ^= isinstance(node, exp.NEQ)
    # A NULL member can produce UNKNOWN even for a non-NULL column.
    if not values or not all(_literal(v) for v in values):
        return None
    return (
        _sql(node.this),
        operator,
        frozenset(_sql(v) for v in values),
        negative,
    )


def _same_test(spec: CaseSpec, node: exp.Expression, *, complement: bool) -> bool:
    return _test_parts(node) == (
        spec.column,
        spec.operator,
        spec.members,
        spec.negated ^ complement,
    )


def parse_case_spec(text: str) -> CaseSpec | None:
    """Accept only predicates for which the column NULL test exhausts UNKNOWN."""
    tree = _parse(text)
    aggregate = None
    if isinstance(tree, (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count)):
        if tree.expressions:
            return None
        aggregate = tree.key.upper()
        tree = tree.this
    if not isinstance(tree, exp.Case) or tree.this is not None or len(tree.args["ifs"]) != 1:
        return None
    branch = tree.args["ifs"][0]
    then = branch.args.get("true")
    fallback = tree.args.get("default")
    if not (_literal(fallback) or isinstance(fallback, exp.Null)) or then is None:
        return None
    if any(isinstance(n, (exp.AggFunc, exp.Case, exp.Window)) for n in then.walk()):
        return None
    parts = _test_parts(branch.this)
    if not parts:
        return None
    return CaseSpec(
        aggregate,
        _sql(branch.this),
        *parts,
        _sql(then),
        _sql(fallback),
    )


def parse_condition_case_branch(
    text: str, *, default_else: str | None = None
) -> ConditionBranch | None:
    """Supply a missing default only after parsing the actual THEN fragment."""
    body = re.sub(r"^WHEN\b", "", text.strip(), count=1, flags=re.I)
    # Only WHEN and END are supplied here. case_markers requires THEN in the input.
    case = _parse(f"CASE WHEN {body} END")
    if (
        not isinstance(case, exp.Case)
        or len(case.args["ifs"]) != 1
        or len(list(case.find_all(exp.Case))) != 1
    ):
        return None
    explicit = case.args.get("default") is not None
    if default_else is not None:
        default = _parse(default_else)
        if (
            default is None
            or not valid_scalar_branch(default)
            or (explicit and case.args["default"] != default)
        ):
            return None
        if not explicit:
            case.set("default", default)
    return ConditionBranch(_sql(case), explicit)


_NULL_ALTERNATIVE = r"(?:或为\s*NULL\s*时|（含\s*NULL）|\(含\s*NULL\))"
_FALLBACK_HINT = re.compile(_NULL_ALTERNATIVE + r".*?计入", re.I | re.S)


def has_case_fallback_hint(masked_text: str) -> bool:
    return _FALLBACK_HINT.search(masked_text) is not None


def valid_fallback_whitespace(text: str) -> bool:
    return re.search(r"[^\S \t\n]", text) is None


_ACTION = re.compile(
    rf"(?P<test>.+?)\s*{_NULL_ALTERNATIVE}"
    r"\s*[,，]?\s*(?:未进入\s*CASE\s*的\s*THEN\s*分支\s*[,，]\s*)?"
    r"(?:该行)?(?:以|按)\s*(?P<value>-?\d+(?:\.\d+)?)\s*计入\s*(?P<agg>SUM|AVG|MIN|MAX)?。?",
    re.I,
)


def prove_case_fallback_prose(case_spec: CaseSpec, text: str) -> bool:
    """Consume the entire fallback sentence, including the NULL alternative."""
    if not valid_fallback_whitespace(text):
        return False
    match = _ACTION.fullmatch(text.strip())
    if not match or match["value"] != case_spec.else_expr or case_spec.aggregate in (None, "COUNT"):
        return False
    if match["agg"] and match["agg"].upper() != case_spec.aggregate:
        return False
    named = re.fullmatch(r"(.+?)\s*(不?在)指定集合内", match["test"])
    if named:
        return (
            case_spec.operator == "IN"
            and named[1] == case_spec.column
            and (named[2] == "在") == case_spec.negated
        )
    test = _parse(match["test"])
    return test is not None and _same_test(case_spec, test, complement=True)


def prove_case_exception_coverage(
    case_spec: CaseSpec, exception_text: str, *, condition_has_explicit_else: bool
) -> bool:
    """The flag must come from a branch matched against this exact CASE."""
    if prove_case_fallback_prose(case_spec, exception_text):
        return True
    test = _parse(exception_text)
    if test is None:
        return False
    test = test.unnest()
    if isinstance(test, exp.Or):
        for inverse, null in ((test.this, test.expression), (test.expression, test.this)):
            null = null.unnest()
            if (
                isinstance(null, exp.Is)
                and isinstance(null.expression, exp.Null)
                and isinstance(null.this.unnest(), exp.Column)
                and _sql(null.this.unnest()) == case_spec.column
                and _same_test(case_spec, inverse, complement=True)
            ):
                return True
        return False
    return condition_has_explicit_else and _same_test(case_spec, test, complement=True)
