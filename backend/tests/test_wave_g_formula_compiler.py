"""Offline coverage for the Wave G executable dataset grammar."""

import pytest
from sqlglot import exp

from semantica_agent.modules.distillation import formula_syntax
from semantica_agent.modules.semantics.native import Invalid
from semantica_agent.modules.semantics.scoped import (
    DIALECTS,
    _check_dataset_expression,
    parse,
    validate_logical_aggregate,
)

FIELDS = {"a", "b", "c", "flag", "x"}


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(a) / SUM(b)",
        "SUM(CASE WHEN flag = 1 THEN a ELSE 0 END / b)",
        "SUM(a) / COALESCE(SUM(b), 0)",
        "SUM(a) / (NULLIF(SUM(b), 0) + 1)",
        "ROUND(COUNT(a) / NULLIF(COUNT(b), 0), 4)",
        "(COUNT(a) + 1) / NULLIF(COUNT(b), 0)",
        "SUM(CASE WHEN flag = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(b), 0)",
        "SUM(a) / NULLIF(SUM(b) / SUM(c), 0)",
        "SUM(x) / 0",
        "SUM(x) / 0.0",
        "SUM(x) / 00.00",
        "COUNT(x) / 2",
        "COUNT(a) / NULLIF(COUNT(b), 0)",
        "SUM(a) / NULLIF(SUM(b), 1)",
    ],
)
def test_reject_unguarded_or_known_integer_division(sql):
    assert formula_syntax.executable_dataset_operands(sql) == frozenset()


def test_legacy_division_remains_valid_without_executable_admission():
    assert validate_logical_aggregate("SUM(a / b)", FIELDS, "sql") == {"a", "b"}
    _check_dataset_expression("SUM(a / b)", FIELDS, "sql")
    assert not formula_syntax.executable_dataset_operands("SUM(a / b)")

    with pytest.raises(Invalid):
        validate_logical_aggregate("SUM(a) / SUM(b)", FIELDS, "sql")
    _check_dataset_expression("SUM(a) / SUM(b)", FIELDS, "sql")
    assert not formula_syntax.executable_dataset_operands("SUM(a) / SUM(b)")

    assert formula_syntax.aggregate_operands("SUM(列)") == frozenset({"列"})
    assert not formula_syntax.executable_dataset_operands("SUM(列)")


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SUM(x / 100.0)", {"x"}),
        ("SUM(x) / 100.0", {"x"}),
        ("SUM(CASE WHEN flag = '是' THEN a ELSE 0 END)", {"flag", "a"}),
        ("SUM(a) - SUM(b)", {"a", "b"}),
        ("SUM(a) + SUM(b)", {"a", "b"}),
        ("SUM(a * b)", {"a", "b"}),
        ("SUM(a) - SUM(b) + SUM(c)", {"a", "b", "c"}),
        ("SUM(a) / NULLIF(SUM(b), 0)", {"a", "b"}),
        ("ROUND(SUM(a) / NULLIF(SUM(b), 0), 4)", {"a", "b"}),
        ("ROUND(SUM(a), 2)", {"a"}),
        ("SUM(CASE WHEN flag = 1 THEN a ELSE 0 END) - SUM(b)", {"flag", "a", "b"}),
        ("AVG(a) + MIN(b) * MAX(c) - COUNT(x)", {"a", "b", "c", "x"}),
    ],
)
def test_executable_dataset_formula(sql, expected):
    operands = formula_syntax.executable_dataset_operands(sql)
    assert isinstance(operands, frozenset)
    assert operands == expected
    _check_dataset_expression(sql, FIELDS, "sql")
    with pytest.raises(Invalid):
        _check_dataset_expression(sql, FIELDS - expected, "sql")


def test_ratio_preserves_source_tree_and_dialect_division_flags(monkeypatch):
    from semantica_agent.modules.semantics import scoped

    sql = "ROUND(SUM(a) / NULLIF(SUM(b), 0), 4)"
    trees = {dialect: parse(sql, dialect, "sql") for dialect in DIALECTS}
    original = {dialect: tree.dump() for dialect, tree in trees.items()}
    monkeypatch.setattr(scoped, "parse", lambda text, dialect, path: trees[dialect])
    tree, operands = formula_syntax.parse_executable_dataset_expression(sql)
    assert operands == {"a", "b"}
    assert tree.dump() == original["presto"]
    assert tree.sql(dialect="presto") == sql
    assert tree.find(exp.Cast) is None
    for dialect, node in trees.items():
        assert node.dump() == original[dialect]


def test_same_tokens_with_different_dialect_precedence_fail_closed(monkeypatch):
    from semantica_agent.modules.semantics import scoped

    sql = "SUM(a) + SUM(b) * SUM(c)"

    def parse_with_different_precedence(text, dialect, path):
        root = parse(text, dialect, path)
        if dialect == "presto":
            return exp.Mul(
                this=exp.Add(this=root.this, expression=root.expression.this),
                expression=root.expression.expression,
            )
        return root

    monkeypatch.setattr(scoped, "parse", parse_with_different_precedence)
    assert not formula_syntax.executable_dataset_operands(sql)
    with pytest.raises(Invalid, match="方言"):
        _check_dataset_expression(sql, FIELDS, "sql")


def test_physical_names_retain_qualifiers_until_logical_binding():
    sql = "SUM(t.A) - SUM(t.b)"
    assert formula_syntax.executable_dataset_operands(sql) == {"t.a", "t.b"}
    assert formula_syntax.executable_dataset_operands("SUM(t.a + db.t.b)") == {"t.a", "db.t.b"}
    assert not formula_syntax.executable_dataset_operands("SUM(t1.a + t2.b)")
    assert not formula_syntax.executable_dataset_operands("SUM(t.a + db.t.b + other.t.c)")
    with pytest.raises(Invalid):
        _check_dataset_expression(sql, {"A", "b"}, "sql")


@pytest.mark.parametrize(
    "sql",
    [
        "COUNT(DISTINCT x)",
        "SUM(DISTINCT x)",
        "SUM(a) + COUNT(DISTINCT x)",
        "SUM(x) OVER (PARTITION BY flag)",
        "SUM(x) FILTER (WHERE flag = 1)",
        "SUM(CASE WHEN flag = 1 THEN a ELSE 1 END) - SUM(b)",
        "SUM(CASE WHEN flag = 1 OR 1 = 1 THEN a ELSE 0 END)",
        "a + b",
        "SUM(a) + b",
        "SUM(a) + SUM(1)",
        "SUM(SUM(x))",
        "SUM((SELECT x))",
        "SUM(a) + (SELECT SUM(b))",
        "SUM(a) /* comment */ + SUM(b)",
        "SUM(a) -- comment",
        "SUM(a); SELECT 1",
        "UNKNOWN_FN(SUM(a))",
        "SUM(UNKNOWN_FN(a))",
        "SUM(CAST(a AS DOUBLE))",
        "ROUND(SUM(a), SUM(b))",
        "SUM(a\u200b)",
        "SUM(\u2800)",
        "SUM(ß) - SUM(ss)",
        "SUM(列)",
        "SUM(CASE WHEN flag = '\u2800' THEN a ELSE 0 END)",
        "SUM(CASE WHEN flag = '\ufe0f' THEN a ELSE 0 END)",
        "SUM(a)" + " " * 1995,
        "(" * 33 + "SUM(a)" + ")" * 33,
        "SUM(a)" + "+1" * 33,
        "SUM(CASE WHEN flag IN (" + ",".join(["1"] * 256) + ") THEN a ELSE 0 END)",
    ],
)
def test_unsafe_or_unbounded_formulas_fail_both_checks(sql):
    assert formula_syntax.executable_dataset_operands(sql) == frozenset()
    with pytest.raises(Invalid):
        _check_dataset_expression(sql, FIELDS, "sql")


@pytest.mark.parametrize(
    ("sql", "single", "verbatim"),
    [
        ("SUM(a * b)", {"a", "b"}, {"a", "b"}),
        ("COUNT(DISTINCT x)", {"x"}, {"x"}),
        ("SUM(DISTINCT x)", {"x"}, {"x"}),
        ("SUM(a) - SUM(b)", set(), {"a", "b"}),
        ("ROUND(SUM(a), 2)", set(), {"a"}),
        ("SUM(a) / SUM(b)", set(), {"a", "b"}),
        ("SUM(CASE WHEN flag = 1 THEN a ELSE 1 END)", set(), {"flag", "a"}),
        ("SUM(SUM(x))", set(), set()),
    ],
)
def test_evidence_grammars_are_unchanged(sql, single, verbatim):
    assert formula_syntax.aggregate_operands(sql) == single
    assert formula_syntax.verbatim_aggregate_operands(sql) == verbatim
