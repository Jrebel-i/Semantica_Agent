"""The confirmation card must reflect the statement that will actually run."""

from semantica_agent.modules.query.confirmation_scope import describe, preserves

TABLE = "hive.demo.sales"
PERIOD = "day_num BETWEEN '20261101' AND '20261130'"
ANDROID = "os_type = 'android'"
BASE = f"SELECT SUM(amount) FROM {TABLE} WHERE {PERIOD} AND {ANDROID}"


def test_describe_keeps_inner_filters_and_reports_only_the_output_limit():
    query = f"WITH sales AS ({BASE} LIMIT 50) SELECT 1 FROM sales"
    card = describe(query, "Presto")
    assert card["row_limit"] is None
    assert len(card["time_filters"]) == 1
    assert PERIOD in card["time_filters"][0]
    assert len(card["filters"]) == 1
    assert ANDROID in card["filters"][0]
    assert describe(query + " LIMIT 7", "Doris")["row_limit"] == 7
    assert describe(f"SELECT amount FROM {TABLE} LIMIT 0", "Presto") == {
        "row_limit": 0,
        "time_filters": [],
        "filters": [],
    }


def test_dates_and_limits_may_change_but_business_codes_and_every_or_branch_are_protected():
    query = BASE + " AND campaign_id = '20261101'"
    edit = (
        f"SELECT SUM(s.amount) FROM {TABLE} s WHERE s.os_type='android' AND "
        "s.campaign_id='20261101' AND s.day_num >= '20261201' AND s.day_num <= '20261231' "
        "AND region='west' LIMIT 8"
    )
    assert preserves(query, "Doris", edit, "Presto")
    for replacement in (
        "1=1 /* os_type = 'android' */",
        "os_type = 'ANDROID'",
        "(os_type = 'android' OR 1=1)",
        "NOT (os_type = 'android')",
        "os_type = 'android' OR os_type = 'ios'",
    ):
        assert not preserves(query, "Doris", query.replace(ANDROID, replacement), "Doris")
    for unsafe in (
        edit.replace("campaign_id='20261101'", "campaign_id='20261102'"),
        edit.replace("day_num", "other_date"),
        edit.replace(TABLE, "hive.demo.unrelated"),
        edit.replace("20261231", "20261232"),
        "DELETE FROM hive.demo.sales",
    ):
        assert not preserves(query, "Doris", unsafe, "Presto")


def test_predicate_must_constrain_the_active_scan_not_a_decoy_or_an_optional_join():
    selected = f"SELECT amount, os_type FROM {TABLE} WHERE {PERIOD} AND {ANDROID}"
    original = f"WITH x AS ({selected}) SELECT SUM(amount) FROM x"
    renamed = f"WITH y AS ({selected}) SELECT SUM(amount) FROM y"
    assert preserves(original, "Doris", renamed, "Doris")
    no_filter = selected.replace(" AND " + ANDROID, "")
    for unsafe in (
        original.replace(selected, no_filter),
        f"WITH x AS ({selected}) SELECT SUM(amount) FROM {TABLE} WHERE {PERIOD}",
        f"SELECT SUM(t.amount) FROM hive.demo.other t LEFT JOIN ({selected}) d "
        "ON t.os_type=d.os_type",
        f"SELECT SUM(amount) FROM (SELECT amount, 'android' AS os_type FROM {TABLE} "
        f"WHERE {PERIOD}) s WHERE {ANDROID}",
    ):
        assert not preserves(original, "Doris", unsafe, "Doris")


def test_column_renaming_cannot_substitute_a_different_physical_field():
    first = f"SELECT amount, os_type AS system FROM {TABLE} WHERE {PERIOD}"
    query = f"SELECT SUM(amount) FROM ({first}) s WHERE system='android'"
    assert preserves(query, "Presto", query.replace("system", "device"), "Presto")
    assert not preserves(query, "Presto", query.replace("os_type", "channel"), "Presto")
    assert not preserves(query, "Presto", query.replace("os_type", "'android'"), "Presto")


def test_card_never_attributes_unused_or_aliased_filters_to_the_active_time_window():
    query = (
        f"WITH unused AS ({BASE}), live AS (SELECT campaign_id AS dt FROM {TABLE}) "
        "SELECT dt FROM live WHERE dt = '20261101'"
    )
    card = describe(query, "Doris")
    assert not card["time_filters"]
    assert len(card["filters"]) == 1 and "20261101" in card["filters"][0]
    assert not preserves(query, "Doris", query.replace("20261101", "20261201"), "Doris")


def test_where_and_having_do_not_substitute_for_each_other_across_join_sides():
    query = (
        f"SELECT SUM(t.amount) FROM {TABLE} t JOIN hive.demo.devices d ON t.id=d.id "
        "WHERE d.os_type='android' HAVING SUM(t.amount) > 10"
    )
    assert preserves(query, "Doris", query + " LIMIT 10", "Doris")
    for wrong in (query.replace("d.os_type", "t.os_type"), query.split(" HAVING")[0]):
        assert not preserves(query, "Doris", wrong, "Doris")


def test_conditional_aggregate_is_an_output_constraint_not_just_a_matching_token():
    expression = f"SUM(CASE WHEN {ANDROID} THEN amount ELSE 0 END)"
    query = f"SELECT {expression} AS revenue FROM {TABLE} WHERE {PERIOD}"
    card = describe(query, "Doris")
    assert any(ANDROID in term for term in card["filters"])
    assert preserves(query, "Doris", query.replace("202611", "202610") + " LIMIT 2", "Doris")
    for replacement in (
        "SUM(amount)",
        expression.replace(ANDROID, ANDROID + " OR 1=1"),
        expression.replace("ELSE 0", "ELSE amount"),
        f"SUM(amount) AS revenue, {expression}",
        f"{expression} AS decoy, SUM(amount)",
        f"SUM(amount) + 0 * {expression}",
    ):
        assert not preserves(query, "Doris", query.replace(expression, replacement), "Doris")


def test_only_the_conditional_projection_consumed_by_the_final_result_counts():
    inner = f"SELECT amount, IF({ANDROID}, amount, 0) AS part FROM {TABLE} WHERE {PERIOD}"
    query = f"WITH s AS ({inner}) SELECT ROUND(SUM(part), 2) FROM s"
    assert any(ANDROID in term for term in describe(query, "Presto")["filters"])
    assert preserves(query, "Presto", query.replace("part", "piece"), "Presto")
    decoy = query.replace("SUM(part)", "SUM(amount)")
    assert not describe(decoy, "Presto")["filters"]
    assert not preserves(query, "Presto", decoy, "Presto")
    assert not preserves(query, "Presto", query.replace("SUM(part)", "MAX(part)"), "Presto")
    unrelated = f"WITH unused AS ({inner}) SELECT SUM(amount) FROM {TABLE} WHERE {PERIOD}"
    assert not preserves(query, "Presto", unrelated, "Presto")
