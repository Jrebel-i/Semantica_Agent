"""Business checks consume the verified S07 manifest and S09's resolved column origins."""

from copy import deepcopy

import pytest
from test_build_sources import compile_project, prepare_warehouse
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.query.mapping import check_mapping
from semantica_agent.modules.query.syntax import analyze, parse_readonly

SALES = "hive.air_dw.dws_air_ticket_sales_1d"
NET = "metric:air__net_sales_amt"
ANDROID = "binding:air__sales_android"
PERIOD = "day_num BETWEEN '20261101' AND '20261130'"


@pytest.fixture
def release(warehouse):
    prepare_warehouse(warehouse)
    return compile_project(warehouse[0], "proj_dw")


def check(manifest, sql, *refs, dialect="Doris"):
    tree = parse_readonly(sql, dialect)
    tables = {
        node["payload"]["table_fqn"]: {col["name"] for col in node["payload"]["columns"]}
        for node in manifest["graph"]
        if node["kind"] == "table"
    }
    analysis = analyze(tree, tables, {})
    return check_mapping(tree, analysis, manifest, set(refs), dialect=dialect)


def test_hidden_or_unmapped_origins_fail_even_through_ctes_subqueries_and_aliases(release):
    query = f"WITH x AS (SELECT net_sales_amt AS x FROM {SALES}) SELECT SUM(x) FROM x"
    field = "field:air.sales.net_amount"
    assert {"dataset:air.sales", field} <= check(release, query)
    for action in ["remove", "quarantine", "batch", "disabled", "dataset"]:
        view = deepcopy(release)
        if action == "remove":
            del view["evidence"][field]
        elif action == "quarantine":
            view["quarantine"][field] = ["已隔离"]
        elif action == "batch":
            view["evidence"][field]["batch_id"] = "other"
        elif action == "disabled":
            view["evidence"][field]["sql_eligible"] = False
        else:
            view["evidence"]["dataset:air.sales"]["sql_eligible"] = False
        for sql in [
            query,
            f"SELECT 1 FROM {SALES} WHERE day_num IN (SELECT net_sales_amt FROM {SALES})",
        ]:
            with pytest.raises(ValueError):
                check(view, sql)


def test_chosen_formula_and_required_period_are_checked_on_the_actual_scan(release):
    expression = "ROUND(SUM(net_sales_amt),2)"
    query = f"SELECT {expression} AS total FROM {SALES} WHERE {PERIOD}"
    for dialect in ("Doris", "Presto"):
        assert NET in check(release, query, NET, dialect=dialect)
        assert NET in check(
            release, f"WITH q AS ({query}) SELECT total AS amount FROM q", NET, dialect=dialect
        )
        assert NET in check(
            release,
            f"SELECT ROUND(SUM(base.amt),2) FROM "
            f"(SELECT net_sales_amt AS amt FROM {SALES} WHERE {PERIOD}) base",
            NET,
            dialect=dialect,
        )
    for invalid in [
        query.replace("net_sales_amt", "issue_ticket_cnt"),
        query.replace("),2", "),0"),
        query.replace(PERIOD, "day_num IS NOT NULL"),
        query.replace("20261101", "20261131"),
        query.replace("20261130", "20261030"),
        query.replace("20261101", "not-a-date"),
        query.replace("20261101", "2026-W01"),
        query + " OR 1=1",
        query.replace(expression, "SUM(net_sales_amt)"),
        query.replace(expression, "SUM(net_sales_amt) AS other, " + expression),
        f"WITH q AS ({query}) SELECT SUM(net_sales_amt) FROM {SALES}",
        f"WITH q AS ({query}) SELECT total + 1 FROM q",
        f"SELECT {expression} FROM {SALES} WHERE EXISTS (SELECT 1 FROM {SALES} WHERE {PERIOD})",
        f"SELECT {expression} FROM (SELECT DISTINCT net_sales_amt FROM {SALES} WHERE {PERIOD}) q",
    ]:
        with pytest.raises(ValueError):
            check(release, invalid, NET)
    for ref in ["metric:missing", "rule:air__refund", "field:air.sales.net_amount"]:
        with pytest.raises(ValueError):
            check(release, query, ref)


def test_selected_binding_is_not_optional(release):
    formula = "ROUND(SUM(net_sales_amt),2)"
    sql = f"SELECT {formula} FROM {SALES} WHERE {PERIOD}"
    filtered = sql + " AND os_type='android'"
    assert ANDROID in check(release, filtered, NET, ANDROID)
    assert ANDROID in check(
        release, f"SELECT os_type FROM {SALES} WHERE os_type='android'", ANDROID
    )
    for wrong in [sql, sql + " AND os_type='Android'", sql + " AND (os_type='android' OR 1=1)"]:
        with pytest.raises(ValueError):
            check(release, wrong, NET, ANDROID)


def test_selected_segment_and_roles_apply_without_client_claims(warehouse, monkeypatch):
    import yaml
    from test_semantic_extensions import tree as role_docs

    formula = "ROUND(SUM(net_sales_amt),2)"
    sql = f"SELECT {formula} FROM {SALES} WHERE {PERIOD}"
    filtered = sql + " AND os_type='android'"
    docs = {path: yaml.safe_dump(doc, allow_unicode=True) for path, doc in role_docs().items()}
    monkeypatch.setattr("test_build_sources._air_docs", lambda: docs)
    prepare_warehouse(warehouse)
    roles = compile_project(warehouse[0], "proj_dw")
    segment = "segment:air__android"
    assert segment in check(roles, filtered, NET, segment)
    with pytest.raises(ValueError):
        check(roles, filtered, NET, ANDROID)
    assert segment not in check(roles, sql, NET)
    with pytest.raises(ValueError):
        check(roles, sql, NET, segment)
    group = f"SELECT arrival,{formula} FROM {SALES} WHERE {PERIOD} GROUP BY arrival"
    binding = "binding:air__arrival"
    assert binding in check(roles, group, NET, binding)
    with pytest.raises(ValueError, match="明确选择"):
        check(roles, group, NET)
    for wrong in [
        group.replace("arrival", "departure"),
        group.replace("arrival", "main_carrier"),
        group + " ,departure",
        sql + " AND departure='ABC'",
    ]:
        with pytest.raises(ValueError):
            check(roles, wrong, NET)
    with pytest.raises(ValueError):
        check(roles, group, NET, "binding:air__departure")


def test_derived_metric_needs_exact_dependencies_and_null_semantics(warehouse):
    from native_adp_helpers import MODEL, commit_adp
    from native_search_helpers import SALES as table
    from test_join_proofs import release as publish
    from test_native_scoped_metrics import CONCEPT, GMV, derived, extension, files, prepare_tables

    prepare_tables(warehouse, routes=True)
    docs = derived()
    model = docs[MODEL]
    ds = model["datasets"][0]
    ds["fields"].append(dict(name="day_num", expression={"sql": "day_num"}))
    for metric in ds["metrics"]:
        extension(metric)["required_filters"] = ["day_num BETWEEN :start_day AND :end_day"]
    for metric in ds["metrics"] + model["metrics"]:
        extension(metric)["supported_dimensions"] = [CONCEPT]
    commit_adp(warehouse[0], files(docs))
    release = publish(warehouse)().manifest
    ratio = "metric:air__rate"
    expression = "ROUND((SUM(paid_cny)-SUM(cost_cny))/NULLIF(SUM(paid_cny),0),2)"
    query = f"SELECT {expression} FROM {table} WHERE {PERIOD}"
    for dialect in ("Presto", "Doris"):
        assert {ratio, GMV, "metric:air__profit"} <= check(release, query, ratio, dialect=dialect)
    for invalid in [
        query.replace("cost_cny", "paid_cny"),
        query.replace("NULLIF(SUM(paid_cny),0)", "SUM(paid_cny)"),
        query.split(" WHERE")[0],
    ]:
        with pytest.raises(ValueError):
            check(release, invalid, ratio)
    grouped = query.replace("SELECT ", "SELECT order_no, ") + " GROUP BY order_no"
    assert any(ref.startswith("binding:") for ref in check(release, grouped, ratio))
    with pytest.raises(ValueError):
        check(release, grouped.replace("order_no", "client_os"), ratio)
    release["quarantine"][GMV] = ["已隔离"]
    with pytest.raises(ValueError):
        check(release, query, ratio)


def test_filtered_optional_join_input_does_not_filter_preserved_rows(release):
    tickets = "hive.air_dw.dwd_air_order_issue_di"
    sql = (
        f"SELECT t.order_id FROM {tickets} t LEFT JOIN "
        f"(SELECT day_num FROM {SALES} WHERE os_type = 'android') s "
        "ON t.day_num = s.day_num"
    )
    with pytest.raises(ValueError):
        check(release, sql, ANDROID)
