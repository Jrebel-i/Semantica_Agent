"""Focused coverage for restricted logical aggregate admission."""

import pytest

from semantica_agent.modules.semantics.native import Invalid, Model
from semantica_agent.modules.semantics.scoped import (
    check_model,
    formula,
    validate_logical_aggregate,
)

FIELDS = ("status", "net_amt", "rate")


def semantic_model(expression, *, fields=FIELDS, metric_variants=(), other_fields=()):
    def make_dataset(name, source, names, metrics):
        return {
            "name": name,
            "source": source,
            "fields": [{"name": name, "expression": {"sql": name}} for name in names],
            "metrics": metrics,
        }

    metric = {
        "name": "conditional_net",
        "expression": {"sql": expression},
        "nonportable_extensions": [
            {
                "vendor_name": "SEMANTICA",
                "data": {
                    "schema_version": 1,
                    "ref": "metric:demo__conditional_net",
                    "metric_variants": list(metric_variants),
                },
            }
        ],
    }
    datasets = [make_dataset("orders", "catalog.schema.orders", fields, [metric])]
    if other_fields:
        datasets.append(
            make_dataset("other_orders", "catalog.schema.other_orders", other_fields, [])
        )
    return Model.model_validate(
        {
            "version": "0.3.0.dev0",
            "name": "demo",
            "datasets": datasets,
        }
    )


def test_validate_logical_aggregate_accepts_simple_sum():
    assert validate_logical_aggregate("SUM(net_amt)", FIELDS, "metric.sql") == {"net_amt"}


@pytest.mark.parametrize(
    "expression",
    [
        "COUNT(net_amt)",
        "AVG(net_amt)",
        "MIN(net_amt)",
        "MAX(net_amt)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt * rate ELSE 0 END)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE 0 END / rate)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE 0 END * 2)",
        "SUM(CASE WHEN status IS NULL THEN net_amt ELSE 0 END + rate + net_amt * rate)",
        "SUM(CASE WHEN status IS NOT NULL THEN COALESCE(-net_amt, -0) ELSE 0.0 END)",
        "SUM(net_amt * rate)",
        "SUM(net_amt + rate)",
        "SUM(net_amt / NULLIF(rate, 0))",
        "AVG(COALESCE(net_amt * rate, 0))",
        "MIN(CASE WHEN status IN ('A', 'B') THEN net_amt + rate ELSE 0 END)",
        "MAX(NULLIF(net_amt, 0))",
        "COUNT(COALESCE(net_amt, 0))",
    ],
)
def test_extended_aggregate(expression):
    expected = {field for field in FIELDS if field in expression}
    assert validate_logical_aggregate(expression, FIELDS, "sql") == expected
    check_model(semantic_model(expression), set())


def test_dataset_and_derived_expressions_stay_separate():
    names = {("ds", "metric"): "ref"}
    assert formula("AGG(ds.metric)", names, None, "sql") == {"ref"}
    for text in (
        "SUM(net_amt) + SUM(rate)",
        "COALESCE(SUM(rate), 0)",
        "ROUND((SUM(net_amt) - SUM(rate)) / NULLIF(SUM(rate), 0), 2)",
        "SUM(CASE WHEN status = 'X' THEN net_amt ELSE 0 END) + COUNT(rate)",
    ):
        assert formula(text, names, FIELDS, "sql") == set()
        with pytest.raises(Invalid):
            formula(text, names, None, "sql")
        with pytest.raises(Invalid):
            validate_logical_aggregate(text, FIELDS, "sql")
    with pytest.raises(Invalid):
        formula("AGG(ds.m1 + ds.m2)", names, None, "sql")
    for text in ("SUM(rate) + net_amt", "SUM(rate) + SUM(1)", "AGG(ds.metric)", "1"):
        with pytest.raises(Invalid):
            formula(text, names, FIELDS, "sql")


@pytest.mark.parametrize(
    "expression, operands",
    [
        (
            "SUM(CASE WHEN status IN ('A', 'B') THEN net_amt ELSE 0 END)",
            {"status", "net_amt"},
        ),
        (
            "SUM(CASE WHEN status IN ('A', 'B') THEN net_amt ELSE 0 END * rate)",
            {"status", "net_amt", "rate"},
        ),
    ],
)
def test_validate_logical_aggregate_accepts_restricted_conditional_forms(expression, operands):
    assert validate_logical_aggregate(expression, FIELDS, "metric.sql") == operands


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(tbl.net_amt)",
        "SUM(db.tbl.net_amt)",
        "SUM(missing_amt)",
    ],
)
def test_validate_logical_aggregate_rejects_qualified_or_undeclared_fields(expression):
    with pytest.raises(Invalid):
        validate_logical_aggregate(expression, FIELDS, "metric.sql")


def test_validate_logical_aggregate_rejects_field_from_another_dataset():
    model = semantic_model("SUM(other_amt)", other_fields=("other_amt",))
    with pytest.raises(Invalid):
        check_model(model, set())


@pytest.mark.parametrize(
    "expression",
    [
        "COUNT(*)",
        "SUM(*)",
        "SUM(1)",
        "SUM(AGG(ds.metric))",
        "SUM(net_amt + SUM(rate))",
        "SUM(net_amt + missing)",
        "SUM(net_amt + 'X')",
        "SUM(net_amt) FILTER (WHERE rate = 1)",
        "SUM(ROUND(rate, 2))",
        "SUM(IFNULL(rate, 0))",
        "SUM(CAST(rate AS DOUBLE))",
        "SUM(rate % net_amt)",
        "SUM(NULLIF(rate, net_amt))",
        "SUM(NULLIF(rate, 1))",
        "SUM(NULLIF(rate, 0, 1))",
        "SUM(COALESCE(rate, 1))",
        "SUM(COALESCE(rate, 0, 1))",
        "SUM(COALESCE(rate, '0'))",
        "SUM(COALESCE(rate, 0,))",
        "SUM(rate,) ",
        "SUM(net_amt) -- comment",
        "SUM(net_amt) /* comment */",
        "SUM(net_amt); SELECT 1",
        "SUM((SELECT net_amt))",
        "SELECT SUM(net_amt)",
        "SUM(net_amt) FROM source_table",
        "SUM(net_amt) WHERE status = 'A'",
        "SUM(net_amt) JOIN other_table ON status = other_status",
        "WITH source AS (SELECT net_amt) SELECT SUM(net_amt)",
        "SUM(net_amt) OVER (PARTITION BY status)",
        "SUM(unsafe_fn(net_amt))",
        "SUM(DISTINCT net_amt)",
        "SUM(DISTINCT CASE WHEN status IN ('A') THEN net_amt ELSE 0 END)",
        "COUNT(DISTINCT net_amt)",
        "SUM(`net_amt`)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE rate END)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE 1 END)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE NULL END)",
        "SUM(CASE WHEN status IN ('A') THEN net_amt END)",
        'SUM(CASE WHEN status = "A" THEN net_amt ELSE 0 END)',
        "SUM(CASE WHEN status = 'A\\'B' THEN net_amt ELSE 0 END)",
        "ＳＵＭ(net_amt)",
        "SUM(net_amt\u200b)",
    ],
)
def test_validate_logical_aggregate_fails_closed_for_unsafe_sql(expression):
    with pytest.raises(Invalid):
        validate_logical_aggregate(expression, FIELDS, "metric.sql")
    with pytest.raises(Invalid):
        formula(expression, {}, FIELDS, "sql")


def test_check_model_preserves_existing_formula_and_rejects_distinct():
    check_model(semantic_model("COUNT(net_amt)"), set())
    check_model(semantic_model("AVG(net_amt)"), set())
    check_model(semantic_model("SUM(net_amt) / NULLIF(SUM(rate), 0)"), set())
    for bad in (
        "SUM(DISTINCT net_amt)",
        "COUNT(DISTINCT net_amt)",
        "ROUND(SUM(net_amt), SUM(rate))",
        "SUM(CASE WHEN status IN ('A') THEN net_amt ELSE rate END)",
    ):
        with pytest.raises(Invalid):
            check_model(semantic_model(bad), set())


def test_check_model_accepts_conditional_metric_and_variant():
    expression = "SUM(CASE WHEN status IN ('A', 'B') THEN net_amt ELSE 0 END * rate)"
    model = semantic_model(
        expression,
        metric_variants=[{"name": "filtered", "sql": expression}],
    )
    check_model(model, set())


@pytest.mark.parametrize("constant", ["'是' = '是'", "'是' = '否'", "1 = 0", "2 >= 1"])
def test_bi_constant_requires_positive_field_guard(constant):
    text = (
        "SUM(CASE WHEN (status = 'A' OR status = 'B') AND "
        f"{constant} THEN net_amt ELSE 0 END * rate)"
    )
    assert validate_logical_aggregate(text, FIELDS, "sql") == {"status", "net_amt", "rate"}
    check_model(semantic_model(text), set())


@pytest.mark.parametrize(
    "condition",
    [
        "1 = 1",
        "'是' = '是'",
        "status = 'A' OR 1 = 1",
        "status = 'A' AND NOT (1 = 0)",
        "status = 'A' AND '1' = 1",
        "status = 'A' AND 'a' < 'b'",
        "status = 'A' AND NULL = NULL",
        "status = 'A' AND LOWER('A') = 'a'",
    ],
)
def test_reject_unguarded_or_coerced_constants(condition):
    with pytest.raises(Invalid):
        validate_logical_aggregate(
            f"SUM(CASE WHEN {condition} THEN net_amt ELSE 0 END)", FIELDS, "sql"
        )


def test_check_model_rejects_unsafe_conditional_metric():
    model = semantic_model("SUM(CASE WHEN status IN ('A') THEN missing_amt ELSE 0 END)")
    with pytest.raises(Invalid):
        check_model(model, set())


@pytest.mark.parametrize(
    ("sql", "columns"),
    [
        ("SUM(ax) / NULLIF(SUM(bx), 0)", {"ax", "bx"}),
        ("ROUND(SUM(ax) / NULLIF(SUM(bx),0), 2)", {"ax", "bx"}),
        ("COALESCE(SUM(ax),0)", {"ax"}),
        ("(SUM(ax) - SUM(bx)) / SUM(cx)", {"ax", "bx", "cx"}),
        ("100 * SUM(ax) / SUM(ax)", {"ax"}),
        ("SUM(CASE WHEN fx = 1 THEN ax ELSE bx END) + 1", {"fx", "ax", "bx"}),
    ],
)
def test_stage2_composite_evidence_keeps_native_admission_closed(sql, columns):
    from semantica_agent.modules.distillation.formula_syntax import (
        aggregate_operands,
        verbatim_aggregate_operands,
    )

    assert verbatim_aggregate_operands(sql) == columns
    assert not aggregate_operands(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "1+2",
        "ax/bx",
        "ROUND(ax,2)",
        "SUM(ax)+bx",
        "SUM(SUM(ax))",
        "SUM(ax)+SUM(1)",
        "SUM(1)+SUM(ax)",
        "SUM(ax) OVER ()",
        "SUM(ax)/NULLIF(SUM(bx),1)",
        "COALESCE(SUM(ax),2)",
        "SUM(ax) /*x*/ +1",
        "SUM(ax)\u200b+1",
        "SUM(ax)+SUM(\u2179)",
        "SUM(ax)+SUM(\u017f)",
        "SUM(ax)" + " " * 1994 + "+1",
        "(" * 33 + "SUM(ax)" + ")" * 33,
        "SUM(ax)" + "+1" * 130,
        "SUM(ax); SELECT 1",
    ],
)
def test_stage2_outer_expression_requires_complete_aggregate_branches(sql):
    from semantica_agent.modules.distillation.formula_syntax import verbatim_aggregate_operands

    assert not verbatim_aggregate_operands(sql)


def test_stage2_verbatim_nonzero_else_stays_blocked_by_scoped_execution_policy():
    from semantica_agent.modules.distillation.formula_syntax import (
        aggregate_operands,
        valid_verbatim_aggregate,
        verbatim_aggregate_operands,
    )

    expr = "SUM(CASE WHEN '是' = '是' THEN net_amt ELSE net_amt - fee_amt END * rate)"
    assert valid_verbatim_aggregate(expr) is True
    assert verbatim_aggregate_operands(expr) == {"net_amt", "fee_amt", "rate"}
    assert aggregate_operands(expr) == frozenset()
    with pytest.raises(Invalid):
        validate_logical_aggregate(expr, (*FIELDS, "fee_amt"), "sql")
    with pytest.raises(Invalid):
        validate_logical_aggregate(
            "SUM(CASE WHEN status = 'A' THEN net_amt ELSE fee_amt END)",
            (*FIELDS, "fee_amt"),
            "sql",
        )
