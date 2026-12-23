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
_SQL = re.compile(r"(?<![a-z_])(not\s+in|in|sum|avg|count|min|max)\s*\(([^()]*)\)", re.I | re.ASCII)


def validate_quote(source, quote):
    if not quote.strip() or quote not in source["text"]:
        raise ValueError("引文不属于冻结来源")


def _facts(text):
    text = unicodedata.normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=")
    comparisons = {(op, Decimal(value), unit) for op, value, unit in _COMPARISON.findall(text)}
    sql = {
        (" ".join(op.upper().split()), re.sub(r"\s*,\s*", ",", args.strip()))
        for op, args in _SQL.findall(text)
    }
    return comparisons, sql


def structured_defects(text, candidate, *, intervals=None):
    codes = []
    before, sql = _facts(text)
    after, expressions = _facts(candidate)
    if before and after and not after <= before:
        codes.append("FORMULA_OR_UNIT_DRIFT")
    for op, args in expressions - sql:
        if any(
            arg.casefold() == args.casefold()
            and (other in ("IN", "NOT IN")) == (op in ("IN", "NOT IN"))
            for other, arg in sql
        ):
            codes.append("NEGATION_INVERSION" if op.endswith("IN") else "FORMULA_OR_UNIT_DRIFT")
    bounds = set(_INTERVAL.findall(text))
    if len(bounds) == 1:
        pair = next(iter(bounds))
        if (intervals is not None and pair not in intervals) or (
            intervals is None and not all(d in candidate for d in pair)
        ):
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


def formula_identifiers(expression: str | None) -> set[str]:
    if not expression:
        return set()
    try:
        tree = sqlglot.parse_one(expression, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return set()
    names = {c.name for c in tree.find_all(exp.Column) if c.name and _ASCII_IDENT.fullmatch(c.name)}
    names.update(
        t.name for t in tree.find_all(exp.Table) if t.name and _ASCII_IDENT.fullmatch(t.name)
    )
    return names


def physical_identifiers(item):
    names = {v.strip("`\"' ") for v in (*item.grain_columns, *item.dimensions)}
    for table in item.source_tables:
        names.update(part.strip("`\"' ") for part in table.split("."))
    for expression in [
        item.formula,
        *(f.expression for f in item.filters if f.kind != "EXPLANATORY"),
    ]:
        try:
            tree = sqlglot.parse_one(expression, read="doris")
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            raise ValueError("物理表达式无法解析") from exc
        names.update(c.name for c in tree.find_all(exp.Column))
        names.update(t.name for t in tree.find_all(exp.Table) if t.name)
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
