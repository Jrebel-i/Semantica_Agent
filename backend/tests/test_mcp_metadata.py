"""S08.3 physical evidence through public SA calls and real S07 publications."""

from itertools import product

from test_build_sources import prepare_warehouse
from test_join_proofs import JOIN, QUEUE, approved, release
from test_project_mcp import account, call, initialize
from test_zone_b_publication import warehouse as warehouse

SALES = "hive.air_dw.dws_air_ticket_sales_1d"
TICKETS = "hive.air_dw.dwd_air_order_issue_di"
TERMINALS = "hive.air_dw.dim_client_terminal"
URL = "/mcp/proj_dw"


def search_warehouse(client, token, query=SALES):
    headers = initialize(client, token, URL)
    result = call(client, headers, url=URL, query=query, zones=["B", "C"])
    assert not result["isError"], result
    return headers


def cli(client, suffix="cli", *, query=SALES):
    token, _ = account(client, suffix=suffix, project="proj_dw")
    headers = search_warehouse(client, token, query)
    return lambda tool, **params: call(client, headers, tool, url=URL, **params)


def test_describe_only_published_fields_and_declared_join_keys(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse)
    digest, item = approved(client)
    release(warehouse)
    ask = cli(client)
    for names in [[], [SALES] * 11, ["air_dw.sales"], [SALES, "hive.another.secret"]]:
        assert ask("describe_tables", table_fqns=names)["isError"]

    def describe():
        result = ask("describe_tables", table_fqns=[SALES, TICKETS])
        assert not result["isError"], result
        return result["structuredContent"]["tables"]

    sales, tickets = describe()
    assert sales["table_fqn"] == SALES
    assert sales["partition_columns"][0]["name"] == "day_num"
    columns = {c["name"]: c for c in sales["columns"]}
    assert columns["net_sales_amt"]["data_type"] == "BIGINT"
    assert "binding:air__sales_android" in columns["os_type"]["mapped_c_refs"]
    assert not sales["recommended_join_keys"]
    keys = tickets["recommended_join_keys"]
    assert len(keys) == 1 and keys[0]["to"] == TERMINALS
    assert keys[0]["keys"] == [["terminal_id", "terminal_id"]]
    path = QUEUE + "/items/" + item["proposal_id"] + "/revoke-join"
    body = dict(revision=1, ref=JOIN, report_sha256=digest, reason="质量复查发现重复键")
    assert client.post(path, json=body).is_success
    assert describe()[1]["recommended_join_keys"] == keys


def test_dimension_binding_is_dataset_specific_and_sa_revocation_invalidates_it(warehouse):
    from native_search_helpers import OTHER_TABLE, SALES, prepare_search
    from test_project_mcp import ACCOUNTS, rpc

    client, gateway, *_ = warehouse
    prepare_search(warehouse)
    release(warehouse)
    calls = len(gateway.submit_calls)
    h, sa = account(client, project="proj_dw")
    headers = search_warehouse(client, h, SALES)

    def lookup(**args):
        return call(client, headers, "lookup_dim_values", url=URL, **args)

    result = lookup(keyword="安卓端")
    assert not result["isError"], result
    matches = result["structuredContent"]["matches"]
    assert {
        (m["table_fqn"], m["column_name"], m["physical_value"], m["display_label"]) for m in matches
    } == {
        (SALES, "client_os", "android", "安卓端"),
        (OTHER_TABLE, "client_os", "android", "安卓端"),
    }
    for k, word in product((1, 2, 1000), ("Android", "安卓")):
        assert len(lookup(keyword=word, top_k=k)["structuredContent"]["matches"]) == min(k, 2)
        for match in matches:
            args = dict(keyword=word, top_k=k, table_fqn=match["table_fqn"])
            assert lookup(**args)["structuredContent"]["matches"] == [match]
            assert not lookup(**args, column_name="day_num")["structuredContent"]["matches"]
    assert not lookup(keyword="承运人")["structuredContent"]["matches"]
    assert "澄清" in str(lookup(keyword="承运人", top_k=1))
    for params in [
        dict(keyword=" "),
        dict(keyword="安卓", top_k=0),
        dict(keyword="安卓", table_fqn="sales"),
    ]:
        assert lookup(**params)["isError"]
    assert len(gateway.submit_calls) == calls
    assert client.delete(ACCOUNTS + "/" + sa).is_success
    assert (
        rpc(
            client,
            headers,
            "tools/call",
            dict(name="lookup_dim_values", arguments=dict(keyword="安卓")),
            url=URL,
        ).status_code
        == 401
    )


def task(key, start, end, shell=False):
    sql = (
        f"INSERT OVERWRITE TABLE hive.air_dw.{end} "
        f"SELECT s.amount AS amount FROM hive.air_dw.{start} s"
    )
    return dict(
        task_id=str(key),
        version_id="2",
        project_name="air_dw",
        task_name="load",
        task_type=1 if shell else 3,
        schedule_cron="0 4 * * *",
        task_src='export API_KEY="do-not-display"\nsubmit_sql_and_wait "' + sql + '"'
        if shell
        else sql + ";",
    )


def test_authorized_path_local_lineage_includes_only_the_pinned_batch(warehouse):
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=i + 1,
            table_name=name,
            column_name="amount",
            data_type="INT",
        )
        for i, name in enumerate(["tmp_raw", "orders", "sales", "summary"])
    ]
    gateway.tasks_rows = [
        task(21, "tmp_raw", "orders", True),
        task(22, "tmp_raw", "orders"),
        task(23, "orders", "sales"),
        task(24, "sales", "orders"),
        task(25, "sales", "summary"),
    ]
    _next(warehouse)
    release(warehouse)
    ask = cli(client)
    raw = "hive.air_dw.tmp_raw"
    summary = "hive.air_dw.summary"
    assert ask("describe_tables", table_fqns=[raw])["isError"]
    assert ask("lookup_dim_values", keyword="1", table_fqn=raw)["isError"]
    assert ask("sample_table_data", table_fqn=raw)["isError"]
    assert not ask("describe_tables", table_fqns=[summary])["structuredContent"]["tables"][0][
        "recommended_join_keys"
    ]

    def trace(**options):
        return ask(
            "trace_lineage", **{"table_fqn": raw, "direction": "downstream", "depth": 5, **options}
        )

    for invalid in [
        dict(depth=0),
        dict(depth=6),
        dict(column_name="missing"),
        dict(table_fqn="hive.another.tmp_raw"),
    ]:
        assert trace(**invalid)["isError"]
    result = trace()
    assert not result["isError"], result
    data = result["structuredContent"]
    assert {t["task_id"] for t in data["tasks"]} == {"21", "22", "23", "24", "25"}
    assert "do-not-display" not in str(data) and "INSERT OVERWRITE" in str(data)
    assert "0 4 * * *" in str(data)
    assert any(edge["cycle"] for edge in data["edges"])
    assert all(not edge["proves_online_join"] for edge in data["edges"])
    assert summary in str(data)
    first = trace(depth=1, include_etl_sql=False)["structuredContent"]
    assert len(first["edges"]) == 2 and "INSERT" not in str(first) and "0 4 * * *" not in str(first)
    fields = trace(table_fqn=summary, column_name="amount", direction="upstream")[
        "structuredContent"
    ]
    assert fields["edges"] and all(e["source_column"] == "amount" for e in fields["edges"])
    gateway.tasks_rows = [task(26, "tmp_raw", "summary")]
    _next(warehouse)
    release(warehouse)
    assert trace()["structuredContent"] == data
    fresh = cli(client, "new")
    assert [
        t["task_id"]
        for t in fresh("trace_lineage", table_fqn=summary)["structuredContent"]["tasks"]
    ] == ["26"]


def test_unresolved_tasks_cannot_disclose_other_catalog_sql_and_expansion_is_bounded(warehouse):
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=i + 1,
            table_name=name,
            column_name="amount",
            data_type="INT",
        )
        for i, name in enumerate(["source", "orders"])
    ]
    unsafe = task(1, "source", "orders")
    unsafe["task_src"] = (
        unsafe["task_src"].rstrip(";") + " JOIN hidden.private.customers x ON x.id=s.amount;"
    )
    gateway.tasks_rows = [unsafe] + [task(i, "source", "orders") for i in range(2, 108)]
    _next(warehouse)
    release(warehouse)
    result = cli(client)("trace_lineage", table_fqn="hive.air_dw.orders", direction="both", depth=1)
    assert not result["isError"]
    data = result["structuredContent"]
    assert "hidden.private" not in str(data)
    assert data["truncated"] and 0 < len(data["edges"]) <= 100
    assert len(data["tasks"]) <= 100


def test_inline_values_must_be_complete_authorized_pairs_and_role_scoped(warehouse, monkeypatch):
    from test_zone_b_publication import BASE, CONFIG
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    monkeypatch.setattr(client.app.state.settings, "dtb_approved_dim_index_sources", "codes")
    assert client.put(
        BASE + "/config", json=CONFIG | dict(sync_dim_index=True, dim_index_source="codes")
    ).is_success
    first = gateway.tables_rows[0]

    def column(i, name, values, source="codes"):
        return dict(
            first,
            column_name=name,
            seq_no=i,
            dim_index_source=source,
            data_type="STRING",
            inline_enum_values=values,
        )

    def record(code, label):
        return dict(physical_value=code, display_label=label)

    gateway.tables_rows = [
        column(1, "owner", [record("01", "甲公司")]),
        column(2, "issuer", [record("02", "甲公司")]),
        column(3, "incomplete", [{"physical_value": "03"}, {"display_label": "甲公司"}]),
        column(4, "other", [record("04", "甲公司")], "other"),
        column(5, "conflict", [record("05", "旧"), record("05", "新")]),
        column(6, "region", [record(str(i), "区域" + str(i)) for i in range(30)]),
    ]
    _next(warehouse)
    release(warehouse)
    ask = cli(client)

    def lookup(**params):
        return ask("lookup_dim_values", **{"keyword": "甲公司", "top_k": 1, **params})

    for limit in (1, 2, 20, 1000):
        response = lookup(top_k=limit)
        assert not response["structuredContent"]["matches"] and "澄清" in str(response)
        for name, expected in (("owner", "01"), ("issuer", "02")):
            response = lookup(column_name=name, top_k=limit)
            (match,) = response["structuredContent"]["matches"]
            assert (match["column_name"], match["physical_value"], match["display_label"]) == (
                name,
                expected,
                "甲公司",
            )
        for params in (
            dict(column_name="incomplete"),
            dict(column_name="other"),
            dict(keyword="新"),
            dict(keyword="旧"),
        ):
            assert not lookup(top_k=limit, **params)["structuredContent"]["matches"]
    assert len(ask("lookup_dim_values", keyword="区域")["structuredContent"]["matches"]) == 10
    assert len(lookup(keyword="区域", top_k=1000)["structuredContent"]["matches"]) == 20


def test_column_edges_do_not_resurrect_a_missing_endpoint_at_the_depth_limit(warehouse):
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    gateway.tables_rows = [
        dict(gateway.tables_rows[0], table_id=11, table_name="source", column_name="new_amount"),
        dict(gateway.tables_rows[0], table_id=12, table_name="orders", column_name="amount"),
    ]
    gateway.tasks_rows = [task(51, "source", "orders")]
    _next(warehouse)
    release(warehouse)
    result = cli(client)(
        "trace_lineage", table_fqn="hive.air_dw.orders", column_name="amount", depth=1
    )
    assert not result["isError"]
    assert result["structuredContent"]["edges"] == []


def test_lineage_omits_sql_with_unapproved_comma_source_or_comments(warehouse):
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=i + 1,
            table_name=name,
            column_name="amount",
            data_type="INT",
        )
        for i, name in enumerate(["source", "orders"])
    ]
    gateway.tasks_rows = []
    for i, suffix in enumerate(
        [", other.region.dim d WHERE s.amount=d.amount", " /* private_note */"]
    ):
        row = task(101 + i, "source", "orders")
        row["task_src"] = row["task_src"].rstrip(";") + suffix + ";"
        gateway.tasks_rows.append(row)
    _next(warehouse)
    release(warehouse)
    result = cli(client)("trace_lineage", table_fqn="hive.air_dw.orders")
    assert result["structuredContent"]["edges"]
    assert "other.region" not in str(result) and "private_note" not in str(result)


def test_swapped_statement_cannot_move_between_tasks(warehouse):
    import json

    from sqlalchemy import select
    from warehouse_build_helpers import _next

    from semantica_agent.modules.warehouse.models import ZoneBTaskSnapshot

    client, gateway, factory, _ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=i + 1,
            table_name=name,
            column_name="amount",
            data_type="INT",
        )
        for i, name in enumerate(["first_src", "second_src", "orders"])
    ]
    gateway.tasks_rows = [task(41, "first_src", "orders"), task(42, "second_src", "orders")]
    _next(warehouse)
    release(warehouse)
    ask = cli(client)
    query = select(ZoneBTaskSnapshot).order_by(ZoneBTaskSnapshot.task_id)
    with factory() as db:
        originals = [json.loads(r.b3_statements_json)[0] for r in db.scalars(query)]

    # #49. Each statement must match its own original task in every identity field.
    for field, index in product(
        (
            "redacted_sql",
            "task_identity_key",
            "source_system",
            "source_project_name",
            "version_id",
            "task_id",
            "statement_index",
            None,
        ),
        (0, 1),
    ):
        with factory.begin() as db:
            for i, row in enumerate(db.scalars(query)):
                statement = originals[i].copy()
                if field and i == index:
                    other = originals[1 - i][field]
                    if other == statement[field]:
                        other = 2 if field == "statement_index" else "other"
                    statement[field] = other
                row.b3_statements_json = json.dumps([statement])
        result = ask("trace_lineage", table_fqn="hive.air_dw.orders")["structuredContent"]
        by_id = {t["task_id"]: t for t in result["tasks"]}
        for i, original in enumerate(originals):
            task_data = by_id[original["task_id"]]
            if field and i == index:
                assert "etl_sql" not in task_data
            else:
                assert original["redacted_sql"] in task_data["etl_sql"]


def test_new_release_omits_incompatible_join_and_partition_keys(warehouse):
    import pytest
    from warehouse_build_helpers import _next

    from semantica_agent.modules.query.grain import declared_join

    client, gateway, *_ = warehouse
    prepare_warehouse(warehouse)
    first = release(warehouse)()
    for column in ("terminal_id", "day_num"):
        for row in gateway.tables_rows:
            if row["table_name"] == TERMINALS.split(".")[-1]:
                row["data_type"] = "BIGINT" if row["column_name"] == column else "STRING"
        _next(warehouse)
        current = release(warehouse)()
        assert current.release_id != first.release_id
        with pytest.raises(ValueError, match="关联键类型不兼容"):
            declared_join(current.manifest, TICKETS, TERMINALS, None)
        result = cli(client, suffix=column)("describe_tables", table_fqns=[TICKETS])
        assert not result["structuredContent"]["tables"][0]["recommended_join_keys"]
        assert "关联键已省略" in result["content"][1]["text"]


def test_describe_reports_live_changes_without_replacing_published_columns(warehouse):
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    ask = cli(client)

    def describe():
        result = ask("describe_tables", table_fqns=[TICKETS])
        assert not result["isError"], result
        return result["structuredContent"]["tables"][0], result["content"][1]["text"]

    original, _ = describe()
    assert original["recommended_join_keys"]
    column = next(
        row
        for row in gateway.tables_rows
        if row["table_name"] == TICKETS.split(".")[-1] and row["column_name"] == "terminal_id"
    )
    column["column_name"] = "new_terminal"
    _next(warehouse)
    table, notice = describe()
    assert table["columns"] == original["columns"]
    assert not table["recommended_join_keys"]
    assert "terminal_id" in notice and "new_terminal" in notice and "固定发布" in notice
    column["column_name"] = "terminal_id"
    _next(warehouse)
    assert describe()[0] == original
