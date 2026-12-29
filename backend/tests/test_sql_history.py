"""S11.3 extracts static, release-backed patterns from authorized history."""

import pytest
from native_governance_helpers import prepare_warehouse
from test_build_sources import compile_project
from test_native_scoped_metrics import PAIR_SQL, approved_pair
from test_query_mapping import PERIOD, SALES
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation.feedback import checked
from semantica_agent.modules.distillation.sql_history import extract


@pytest.fixture
def release(warehouse):
    prepare_warehouse(warehouse)
    return compile_project(warehouse[0], "proj_dw")


QUERY = f"SELECT SUM(net_sales_amt) AS total FROM {SALES} WHERE {PERIOD} AND os_type='example_os'"


def test_pattern_discards_values_and_aliases_but_distinguishes_aggregation(release):
    hint = extract(QUERY, "Presto", release)
    changed = (
        QUERY.replace("total", "other").replace("example_os", "sample").replace("202611", "202510")
    )
    assert hint == extract(changed, "Presto", release)
    assert (
        hint.template_hash != extract(QUERY.replace("SUM", "AVG"), "Presto", release).template_hash
    )
    assert hint.tables == [SALES]
    assert "net_sales_amt" in hint.terms and 1 <= len(hint.terms) <= 5
    assert SALES in hint.summary and "SUM" in hint.summary
    assert checked(hint.summary, 400) == hint.summary
    assert all(term not in repr(hint) for term in ["total", "example_os", "20261101", "SELECT"])


def test_history_requires_an_explicit_field_with_current_mapping_even_in_ctes(release):
    query = f"WITH x AS (SELECT net_sales_amt AS amount FROM {SALES}) SELECT amount FROM x"
    hint = extract(query, "Doris", release)
    assert hint.terms == ["net_sales_amt"]
    assert "amount" not in hint.summary
    for projection in ("*", "1", "COUNT(*)", "unpublished"):
        with pytest.raises(ValueError):
            extract(f"SELECT {projection} FROM {SALES}", "Doris", release)
    release["quarantine"]["field:air_order.orders.pay_amount"] = ["项目来源已撤回"]
    with pytest.raises(ValueError):
        extract(query, "Doris", release)


def test_sensitive_unsafe_or_ambiguous_input_is_rejected_without_echo(release, caplog):
    caplog.set_level("DEBUG")
    for text in [
        "SHOW PRIVATE_CANARY",
        QUERY + "; SHOW PRIVATE_CANARY",
        QUERY.replace("example_os", "PRIVATE_CANARY@example.org"),
        QUERY.replace("example_os", "13800000000"),
        QUERY.replace("total", "phone_number"),
        QUERY.replace("total", '"PRIVATE_CANARY 123"'),
        QUERY.replace("SUM", "PRIVATE_CANARY"),
        f"SELECT day_num FROM {SALES} a JOIN {SALES} b ON a.day_num=b.day_num",
        f"DELETE FROM {SALES}",
        QUERY.replace("net_sales_amt", "PRIVATE_CANARY"),
    ]:
        with pytest.raises(ValueError) as failure:
            extract(text, "Presto", release)
        assert failure.value.__context__ is None
        for marker in ("PRIVATE_CANARY", "13800000000", "phone_number"):
            assert marker not in str(failure.value) + caplog.text


def test_history_requires_reviewed_join_keys_and_unambiguous_field_origins(warehouse):
    read, _, _ = approved_pair(warehouse)
    published = read().manifest
    left, right = "hive.air_dw.eligible_orders", "hive.air_dw.other_orders"
    sql = PAIR_SQL
    hint = extract(sql, "Presto", published)
    assert hint.tables == sorted([left, right])
    assert "SUM" in hint.summary and "order_no" in hint.terms
    for unsafe in [
        sql.replace("a.order_no=b.order_no", "a.v=b.v"),
        sql.replace("a.order_no=b.order_no", "order_no=b.order_no"),
        sql.replace(" GROUP BY order_no", "", 1),
    ]:
        with pytest.raises(ValueError):
            extract(unsafe, "Presto", published)


def test_two_competing_approved_mappings_cannot_mint_one_candidate(release):
    original = "field:air_order.orders.pay_amount"
    other = "field:air_order.orders.alternate_amount"
    evidence = {**release["evidence"], other: dict(release["evidence"][original])}
    old = next(node for node in release["graph"] if node["id"] == original)
    duplicate = {**old, "id": other}
    for dialect in ("Presto", "Doris"):
        expected = extract(QUERY, dialect, release)
        for graph in ([*release["graph"], duplicate], [duplicate, *release["graph"]]):
            view = {**release, "graph": graph, "evidence": evidence}
            with pytest.raises(ValueError):
                extract(QUERY, dialect, view)
            for inactive in (original, other):
                view["quarantine"] = {**release["quarantine"], inactive: ["项目来源已撤回"]}
                assert extract(QUERY, dialect, view) == expected


def test_optional_output_and_table_aliases_preserve_the_pattern_and_field_order(release):
    original = f"SELECT net_sales_amt, day_num FROM {SALES}"
    hint = extract(original, "Presto", release)
    for query in (
        f"SELECT net_sales_amt AS amount, day_num FROM {SALES}",
        f"SELECT s.net_sales_amt, s.day_num FROM {SALES} AS s",
    ):
        assert hint == extract(query, "Presto", release)
    assert extract(QUERY, "Doris", release) == extract(
        QUERY.replace(" AS total", ""), "Doris", release
    )
    reordered = f"SELECT s.day_num, s.net_sales_amt FROM {SALES} s"
    assert hint.template_hash != extract(reordered, "Presto", release).template_hash
