"""S09 uses a real S11 approval and its S07 publication, never a client-supplied flag."""

from itertools import product

import pytest
from test_build_sources import prepare_warehouse
from test_join_proofs import JOIN, approved, release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.query.grain import check_grain
from semantica_agent.modules.query.syntax import analyze, parse_readonly

LEFT = "hive.air_dw.dwd_air_order_issue_di"
RIGHT = "hive.air_dw.dim_client_terminal"
ON = "t.terminal_id = d.terminal_id AND t.day_num = d.day_num"
SQL = (
    f"SELECT COUNT(t.ticket_no) FROM {LEFT} t JOIN {RIGHT} d ON {ON} "
    "WHERE t.day_num=1 AND d.day_num=1"
)


@pytest.fixture
def published(warehouse):
    prepare_warehouse(warehouse)
    approved(warehouse[0])
    return release(warehouse)().manifest


def check(sql, view, dialect="Presto"):
    tables = {
        n["payload"]["table_fqn"]: n["payload"] for n in view["graph"] if n["kind"] == "table"
    }
    tree = parse_readonly(sql, dialect)
    analysis = analyze(
        tree,
        {name: {c["name"] for c in table["columns"]} for name, table in tables.items()},
        {name: set(table["partition_columns"]) for name, table in tables.items()},
    )
    assert not analysis.partition_errors
    return check_grain(tree, analysis, view)


def test_join_requires_declared_direction_and_complete_keys(published):
    keys = ("terminal_id", "day_num")
    for dialect, first, second, reverse in product(("Doris", "Presto"), keys, keys, (True, False)):
        left, right = ("d", "t") if reverse else ("t", "d")
        on = " AND ".join(f"{left}.{key} = {right}.{key}" for key in (first, second))
        statement = SQL.replace(ON, on)
        if first != second:
            assert check(statement, published, dialect) == {JOIN}
        else:
            with pytest.raises(ValueError, match="fanout_grain_check"):
                check(statement, published, dialect)
    for sql in [
        SQL.replace(" AND t.day_num = d.day_num", ""),
        SQL.replace(ON, "1=1"),
        SQL.replace(f"{LEFT} t JOIN {RIGHT} d", f"{RIGHT} d JOIN {LEFT} t"),
    ]:
        with pytest.raises(ValueError, match="fanout_grain_check"):
            check(sql, published)


def test_metric_windows_cannot_borrow_bounds_from_another_scan(published):
    from test_join_proofs import METRIC
    from test_query_mapping import NET, SALES
    from test_query_mapping import check as check_metrics

    # Exercise mapping independently of join approval with two dated metrics.
    window = published["evidence"][NET]["payload"]["required_filters"]
    published["evidence"][METRIC]["payload"]["required_filters"] = window
    node = next(n for n in published["graph"] if n["id"] == METRIC)
    node["payload"]["required_filters"] = window
    sql = (
        f"SELECT ROUND(SUM(s.net_sales_amt),2), COUNT(t.ticket_no) FROM {SALES} s "
        f"JOIN {LEFT} t ON s.day_num=t.day_num WHERE "
    )
    first = "s.day_num=20260601 AND "
    second = "t.day_num>=20260601 AND t.day_num<=20260601"
    assert {NET, METRIC} <= check_metrics(published, sql + first + second, NET, METRIC)
    with pytest.raises(ValueError, match="时间窗口不一致"):
        different = "t.day_num>=20260601 AND t.day_num<=20260602"
        check_metrics(published, sql + first + different, NET, METRIC)
    with pytest.raises(ValueError, match="时间窗口不一致"):
        check_metrics(
            published,
            sql + "s.day_num='20260601' AND t.day_num='2026-06-01'",
            NET,
            METRIC,
        )
    with pytest.raises(ValueError, match="必选筛选"):
        check_metrics(published, sql + "s.day_num>=20260601 AND t.day_num<=20260630", NET, METRIC)


def test_filtered_optional_join_input_does_not_filter_preserved_rows(published):
    """A filtered right input proves the selected slice only for an inner join."""
    from test_join_proofs import METRIC

    from semantica_agent.modules.query.validation import validate

    binding = "binding:air__terminal_android"
    selected = (
        f"SELECT day_num, terminal_id FROM {RIGHT} WHERE os_platform_code='android' AND day_num=1"
    )
    for dialect, join, cte in product(
        ("Doris", "Presto"), ("JOIN", "INNER JOIN", "LEFT JOIN", "LEFT OUTER JOIN"), (True, False)
    ):
        prefix, source = (f"WITH d AS ({selected}) ", "d") if cte else ("", f"({selected}) d")
        sql = (
            f"{prefix}SELECT COUNT(t.ticket_no) FROM {LEFT} t {join} {source} "
            f"ON {ON} WHERE t.day_num=1"
        )
        result, refs = validate(
            published, sql, dialect, {METRIC, binding}, allow_manifest_fallback=True
        )
        if join.startswith("LEFT"):
            assert not result["valid"] and "左关联右侧" in str(result["errors"]), result
        else:
            assert result["valid"] and {JOIN, METRIC, binding} <= set(refs), result


def test_two_facts_only_combine_after_grouping_on_the_same_complete_keys(warehouse, monkeypatch):
    import sqlite3

    import test_build_sources
    import test_join_proofs
    import yaml

    docs = test_join_proofs._air_docs()
    path = test_join_proofs.PATH
    mapping = yaml.safe_load(docs[path])
    ds = mapping["datasets"][-1]
    ds["fields"].append(dict(name="revenue", expression=dict(sql="revenue_amt")))
    ds["source"] = "hive.air_dw.revenue_daily"
    ds["metrics"] = [
        dict(
            name="revenue_total",
            display_name="销售金额",
            description="每日按终端汇总",
            expression=dict(sql="SUM(revenue)"),
            nonportable_extensions=[
                dict(
                    vendor_name="SEMANTICA", data=dict(schema_version=1, ref="metric:air__revenue")
                )
            ],
        )
    ]
    docs[path] = yaml.safe_dump(mapping, allow_unicode=True)
    for fixture in [test_build_sources, test_join_proofs]:
        monkeypatch.setattr(fixture, "_air_docs", lambda: docs)
    prepare_warehouse(warehouse)
    approved(warehouse[0])
    view = release(warehouse)().manifest
    right = ds["source"]
    direct = SQL.replace(RIGHT, right).replace("COUNT(t.ticket_no)", "SUM(d.revenue_amt)")
    grouped = f"""WITH a AS (
        SELECT terminal_id,day_num,COUNT(ticket_no) AS cnt FROM {LEFT}
        WHERE day_num=1 GROUP BY terminal_id,day_num),
      b AS (SELECT terminal_id,day_num,SUM(revenue_amt) AS amt FROM {right}
        WHERE day_num=1 GROUP BY terminal_id,day_num)
      SELECT SUM(d.amt) AS amount,SUM(t.cnt)/NULLIF(SUM(d.amt),0) AS rate
      FROM a t JOIN b d ON {ON}"""
    # Only fixed synthetic statements run in memory. No submitted query reaches a service.
    with sqlite3.connect(":memory:") as db:
        db.executescript("""CREATE TABLE tickets(terminal_id,day_num,ticket_no);
            INSERT INTO tickets VALUES(1,1,11),(1,1,12);
            CREATE TABLE revenue(terminal_id,day_num,revenue_amt);
            INSERT INTO revenue VALUES(1,1,50),(2,1,0);""")

        def run(sql):
            return db.execute(sql.replace(LEFT, "tickets").replace(right, "revenue")).fetchone()

        assert run(direct) == (100,)
        assert run(grouped)[0] == run("SELECT SUM(revenue_amt) FROM revenue")[0] == 50
        db.execute("UPDATE revenue SET revenue_amt=0")
        assert run(grouped) == (0, None)
    for sql in (
        direct,
        grouped.replace(
            "GROUP BY terminal_id,day_num)", "GROUP BY terminal_id,day_num,ticket_no)", 1
        ),
    ):
        with pytest.raises(ValueError, match="fanout_grain_check"):
            check(sql, view)
    assert check(grouped, view) == {JOIN}
    del view["evidence"]["metric:air__revenue"]
    with pytest.raises(ValueError, match="fanout_grain_check"):
        check(direct, view)
    with pytest.raises(ValueError, match="fanout_grain_check"):
        check(
            "WITH x AS ("
            + direct.replace("SUM(d.revenue_amt)", "d.revenue_amt AS r")
            + ") SELECT SUM(r) FROM x",
            view,
        )


def test_only_structural_join_changes_block_validation(published):
    from copy import deepcopy

    # Exercise legacy proof mutations even when the current compiler omits the map.
    published["join_proofs"] = {JOIN: {"right": {}, "scope": {}}}
    for path, value in (
        (("join_proofs",), {}),
        (("join_proofs", JOIN, "right", "distinct_keys"), 1),
        (("join_proofs", JOIN, "right", "overlapping_intervals"), 1),
        (("join_proofs", JOIN, "scope", "batch_id"), "other"),
        (("join_proofs", JOIN, "scope", "mapping_sha256"), "0" * 64),
        (("join_proofs", JOIN, "expires_at"), "2020-01-01T00:00:00+00:00"),
        (("join_proofs", JOIN, "decision_id"), None),
        (("join_proofs", JOIN, "commit"), "changed"),
        (("evidence", JOIN, "sql_eligible"), False),
        (("evidence", "field:air.tickets.terminal_id", "sql_eligible"), False),
        (("evidence", "dataset:air.terminals", "payload", "grain"), ["os"]),
        (("quarantine", "table:" + RIGHT), ["unavailable"]),
    ):
        view = deepcopy(published)
        target = view
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        assert check(SQL, view) == {JOIN}
    for path, value in (
        (("quarantine", JOIN), ["已废弃关联"]),
        (("evidence", JOIN, "payload", "cardinality"), "ManyToMany"),
        (("evidence", JOIN, "payload", "join_keys"), []),
        (("evidence", JOIN, "payload", "partition_alignment"), None),
        (("evidence", JOIN, "payload", "is_default_join"), False),
    ):
        view = deepcopy(published)
        target = view
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        with pytest.raises(ValueError, match="fanout_grain_check"):
            check(SQL, view)


def test_derived_aliases_do_not_hide_wrong_keys_or_operators(published):
    wrapped = SQL.replace(
        f"{LEFT} t", f"(SELECT ticket_no,terminal_id AS k,day_num FROM {LEFT} WHERE day_num=1) t"
    ).replace("t.terminal_id", "t.k")
    assert check(wrapped, published, "Doris") == {JOIN}
    for sql in (
        wrapped.replace("terminal_id AS k", "ticket_no AS k"),
        wrapped.replace("terminal_id AS k", "UPPER(terminal_id) AS k"),
        SQL.replace(ON, f"({ON}) OR 1=1"),
        SQL.replace(ON, ON + " AND t.day_num=d.day_num"),
    ):
        with pytest.raises(ValueError, match="fanout_grain_check"):
            check(sql, published)


def test_filter_subquery_does_not_bypass_join_approval(published):
    sql = (
        f"SELECT ticket_no FROM {LEFT} WHERE day_num=1 AND terminal_id IN ("
        f"SELECT terminal_id FROM {RIGHT} WHERE day_num=1)"
    )
    with pytest.raises(ValueError, match="fanout_grain_check"):
        check(sql, published)
