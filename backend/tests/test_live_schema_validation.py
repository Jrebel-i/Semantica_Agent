"""ADR 0005 · committed semantics and the latest delivered physical schema."""

import json
from copy import deepcopy
from dataclasses import replace
from functools import partial

import pytest
from sqlalchemy import event, select
from test_build_sources import compile_project, prepare_warehouse
from test_join_proofs import JOIN, METRIC
from test_query_grain import LEFT, ON, RIGHT, SQL
from test_query_grain import published as published
from test_query_mapping import NET, PERIOD, SALES
from test_zone_b_publication import BASE, pull
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.query.grain import declared_join, types_compatible
from semantica_agent.modules.query.live_schema import (
    catalog_from_manifest,
    check_physical_drift,
    referenced_tables_for_refs,
    resolve_live_schema,
)
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import dependencies
from semantica_agent.modules.query.validation import validate
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish

validate_offline = partial(validate, allow_manifest_fallback=True)

SALES_SQL = f"SELECT ROUND(SUM(net_sales_amt),2) FROM {SALES} WHERE {PERIOD}"
PROJECT = "proj_dw"


def test_join_uses_declarations_even_without_current_proofs(published):
    view = published
    view.pop("reviews", None)
    view["evidence"]["dataset:air.terminals"]["payload"]["grain"] = []
    for ref in (JOIN, METRIC):
        view["quarantine"][ref] = ["缺少证明"]
        view["evidence"][ref].update(sql_eligible=False, status="invalid", batch_id="old")
    view["graph"] = [n for n in view["graph"] if n["id"] not in (JOIN, METRIC)]
    for proof in ({"expires_at": "2000-01-01"}, {"revoked": True}, None):
        view["grain_proofs"] = {"sales": proof} if proof else {}
        view["join_proofs"] = {JOIN: proof} if proof else {}
        result, refs = validate_offline(view, SQL, "Doris", {METRIC})
        assert result["valid"] and JOIN in refs, result
    assert result["warnings"] == ["关联唯一性尚未核验"]
    for sql in (
        SQL.replace(ON, "t.day_num=d.day_num"), SQL.split(" WHERE")[0],
        SQL.replace("SELECT", "DELETE"),
    ):
        assert not validate_offline(view, sql, "Doris", {METRIC})[0]["valid"]
    view["quarantine"][METRIC] = ["已废弃 · 旧口径"]
    assert "已废弃" in str(validate_offline(view, SQL, "Doris", {METRIC})[0]["errors"])


def test_join_ambiguity_and_fanout_are_still_rejected(published):
    assert not published.get("join_proofs")
    items = published["evidence"]
    assert referenced_tables_for_refs(published, [JOIN]) == {LEFT, RIGHT}
    items["join:other"] = deepcopy(items[JOIN])
    assert "唯一" in str(validate_offline(published, SQL, "Doris", set())[0]["errors"])
    published["quarantine"]["join:other"] = ["已废弃"]
    assert validate_offline(published, SQL, "Doris", set())[0]["valid"]
    right = SQL.replace("COUNT(t.ticket_no)", "SUM(d.terminal_id)")
    assert "右侧度量" in str(validate_offline(published, right, "Doris", set())[0]["errors"])
    items["metric:right"] = dict(payload=dict(dataset="air.terminals"))
    assert "跨事实表" in str(validate_offline(published, SQL, "Doris", set())[0]["errors"])


def _deliver(warehouse, batch_id):
    client, _, factory, root = warehouse
    with factory() as db:
        row = db.get(DtbPullBatch, batch_id)
        tables = db.scalars(select(ZoneBTableSnapshot).filter_by(batch_id=batch_id)).all()
        publish(root, json.loads(row.manifest_json), tables)
    response = client.post(f"{BASE}/batches/{batch_id}/confirm-import")
    assert response.is_success, response.text


def test_latest_delivered_drop_and_recovery_without_rebuild(warehouse):
    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    view = compile_project(client, PROJECT)
    original = deepcopy(view)
    names = referenced_tables_for_refs(view, {NET})
    assert names == {SALES}

    def latest():
        with factory() as db:
            return resolve_live_schema(
                db, client.app.state.settings, PROJECT, names,
                expected_scope_hash=view["scope_hash"],
            )

    before = latest()
    first, _ = validate(view, SALES_SQL, "Doris", {NET}, live_schema=before)
    assert first["valid"], first
    rows = gateway.tables_rows
    gateway.tables_rows = [r for r in rows if r["column_name"] != "net_sales_amt"]
    staged = pull(client)
    assert latest() == before
    _deliver(warehouse, staged["batch_id"])
    dropped = latest()
    error = f"物理列已不存在于最新数仓快照 · {SALES}.net_sales_amt"
    findings = check_physical_drift(view, [NET], dropped)
    assert findings == [dict(
        kind="column_missing", table_fqn=SALES, column="net_sales_amt",
        ref="field:air.sales.net_amount", available_columns=sorted(dropped.table_columns()[SALES]),
        message=error,
    )]
    legacy = deepcopy(view)
    legacy["evidence"][NET]["sources"] = []
    assert check_physical_drift(legacy, [NET], dropped) == findings
    failed, _ = validate(view, SALES_SQL, "Doris", {NET}, live_schema=dropped)
    assert not failed["valid"] and failed["errors"] == [error]
    gateway.tables_rows = [r for r in rows if r["column_name"] != "issue_ticket_cnt"]
    _deliver(warehouse, pull(client)["batch_id"])
    restored = latest()
    assert "issue_ticket_cnt" in before.table_columns()[SALES] - restored.table_columns()[SALES]
    result, _ = validate(view, SALES_SQL, "Doris", {NET}, live_schema=restored)
    assert result["valid"] and result["dependency_digest"] != first["dependency_digest"]
    same_batch = replace(restored, batch_id=before.batch_id)
    assert dependencies(view, [NET], live_schema=same_batch) != dependencies(
        view, [NET], live_schema=before
    )
    assert view == original


def test_bounded_reads_and_scope_and_projection_checks(warehouse):
    client, _, factory, _ = warehouse
    batch = prepare_warehouse(warehouse)
    statements = []

    def trace(conn, cursor, statement, parameters, context, executemany):
        if "zone_b_table_snapshots" in statement:
            statements.append(statement)

    with factory() as db:
        event.listen(db.connection(), "before_cursor_execute", trace)
        args = db, client.app.state.settings, PROJECT
        empty = resolve_live_schema(*args, [])
        assert empty.tables == {} and empty.batch_id == batch["batch_id"] and not statements
        schema = resolve_live_schema(*args, [SALES, SALES])
        assert set(schema.tables) == {SALES} and len(statements) == 1
        assert "table_fqn IN" in statements[0]
        assert "b2_" not in statements[0] and "b3_" not in statements[0]
        assert schema.digest_for([SALES, SALES]) == schema.schema_digest
        with pytest.raises(AppError) as error:
            resolve_live_schema(*args, [], expected_scope_hash="other")
        assert error.value.code == "BUILD_SCOPE_CHANGED"
        row = db.scalar(select(ZoneBTableSnapshot).filter_by(table_fqn=SALES))
        for attr, broken in (
            ("columns_json", "{}"), ("partition_columns_json", "[]"),
            ("b1_ossie_yaml", "a: 1\na: 2"), ("b1_sha256", "0" * 64),
        ):
            old = getattr(row, attr)
            setattr(row, attr, broken)
            db.flush()
            with pytest.raises(AppError) as error:
                resolve_live_schema(*args, [SALES])
            assert error.value.code == "SNAPSHOT_STALE"
            setattr(row, attr, old)
        row.query_policy = "lineage_only"
        db.flush()
        assert not resolve_live_schema(*args, [SALES]).tables
        db.get(DtbPullConfig, PROJECT).baseline_pending = True
        db.flush()
        with pytest.raises(AppError):
            resolve_live_schema(*args, [])


def test_only_exact_physical_scope_can_read_unmapped_live_columns(published):
    schema = catalog_from_manifest(published)
    scope = dict(table=SALES, columns=["day_num", "net_sales_amt"])
    sql = f"SELECT net_sales_amt FROM {SALES} WHERE {PERIOD}"
    field = published["evidence"]["field:air.sales.net_amount"]
    field["payload"]["extended_metadata"] = {"hidden": True}
    assert not validate(published, SALES_SQL, "Doris", {NET}, live_schema=schema)[0]["valid"]
    empty = dict(evidence={}, graph=[])
    for expected in (None, scope, dict(scope, columns=["day_num"])):
        result, _ = validate(
            empty, sql, "Doris", set(), physical_scope=expected, live_schema=schema
        )
        assert result["valid"] == (expected == scope), result
    missing = catalog_from_manifest(empty)
    findings = check_physical_drift(published, [NET], missing)
    assert findings[0]["kind"] == "table_missing" and findings[0]["table_fqn"] == SALES


def test_unknown_or_contradictory_partition_metadata_is_rejected(published):
    node = next(n for n in published["graph"] if n["id"] == "table:" + SALES)
    for change in ("unknown_seq_columns", "unknown", "non_partition", "extra_partition"):
        broken = deepcopy(node)
        data = broken["payload"]
        if change == "unknown_seq_columns":
            data[change] = ["net_sales_amt"]
        elif change == "extra_partition":
            next(c for c in data["columns"] if c["name"] == "net_sales_amt")[
                "partition_status"
            ] = "partition"
        else:
            name = "net_sales_amt" if change == "unknown" else "day_num"
            next(c for c in data["columns"] if c["name"] == name)["partition_status"] = change
        schema = catalog_from_manifest(dict(graph=[broken]))
        assert schema.get_table(SALES).partition_error == "数仓快照分区信息不明或不一致"
        res, _ = validate(
            dict(published, graph=[broken]), SALES_SQL, "Doris", {NET}, live_schema=schema
        )
        assert not res["valid"] and "分区信息不明或不一致" in str(res["errors"])
    # Unrelated table with unknown_seq_columns must NOT break a healthy query on another table.
    unrelated = deepcopy(node)
    unrelated["id"] = "table:hive.air_dw.unrelated_unknown_part"
    unrelated["payload"]["table_fqn"] = "hive.air_dw.unrelated_unknown_part"
    unrelated["payload"]["unknown_seq_columns"] = ["net_sales_amt"]
    mixed = deepcopy(published)
    mixed["graph"].append(unrelated)
    ok, _ = validate_offline(mixed, SALES_SQL, "Doris", {NET})
    assert ok["valid"], ok


def test_collection_and_declaration_bind_the_same_physical_identity(published):
    sql = f"SELECT net_sales_amt FROM {SALES} WHERE {PERIOD}"
    identity = dict(release_id="release-1", published_digest="a" * 64)
    for view in (published, dict(graph=[], evidence={})):
        args = view, sql, "Doris", set()
        schema = catalog_from_manifest(published)
        first, refs = validate(*args, collect_scope=True, live_schema=schema, **identity)
        assert first["valid"], first
        second, declared = validate(
            *args, physical_scope=first["verified_scope"], live_schema=schema, **identity
        )
        assert second["valid"] and refs == declared == ["table:" + SALES]
        assert first["dependency_digest"] == second["dependency_digest"]
        assert dependencies(dict(view, **identity), refs, live_schema=schema) == first[
            "dependency_digest"
        ]
        for change in (dict(release_id="other"), dict(published_digest="b" * 64)):
            assert dependencies(view, refs, live_schema=schema, **(identity | change)) != first[
                "dependency_digest"
            ]


def test_physical_checks_reject_joins_from_different_models(published):
    other = RIGHT + "_other"
    items = published["evidence"]
    node = deepcopy(next(n for n in published["graph"] if n["id"] == "table:" + RIGHT))
    node["id"] = "table:" + other
    node["payload"]["table_fqn"] = other
    published["graph"].append(node)
    for ref, item in list(items.items()):
        if ref.startswith(("dataset:air.terminals", "field:air.terminals.")):
            clone = deepcopy(item)
            clone["table_ref"] = other
            clone["payload"]["table_ref"] = other
            clone["sources"] = [s.replace(RIGHT, other) for s in clone["sources"]]
            items[ref.replace("air.terminals", "air.other")] = clone
    join = items["join:other"] = deepcopy(items[JOIN])
    join["payload"]["to"] = "air.other"
    sql = SQL.replace(" WHERE", f" JOIN {other} x ON {ON.replace('d.', 'x.')} WHERE")
    sql += " AND x.day_num=1"
    args = published, sql, "Doris", set()
    initial, _ = validate_offline(*args, collect_scope=True)
    assert initial["valid"], initial
    join["payload"]["model"] = "other"
    for options in (dict(collect_scope=True), dict(physical_scope=initial["verified_scope"])):
        result, _ = validate_offline(*args, **options)
        assert not result["valid"] and "不同模型" in str(result["errors"])


def test_live_visibility_restrictions_survive_legacy_quarantine(published):
    schema = catalog_from_manifest(published)
    legacy = ["grain_proof", "join_proof", "b1_column_missing"]
    for reason in ("项目来源已撤回", "证据损坏或授权失效"):
        for ref in (METRIC, JOIN, "dataset:air.terminals", "field:air.terminals.terminal_id",
                    "table:" + RIGHT):
            published["quarantine"][ref] = legacy + [reason]
            result, _ = validate(published, SQL, "Doris", {METRIC}, live_schema=schema)
            assert not result["valid"], ref
            with pytest.raises(ValueError, match=reason):
                dependencies(published, [METRIC], live_schema=schema)
            if ref != METRIC:
                with pytest.raises(ValueError):
                    declared_join(published, LEFT, RIGHT, None, live_schema=schema)
            if ref == METRIC:
                with pytest.raises(ValueError, match=reason):
                    Mapping(published, {METRIC}, live_schema=schema)
            else:
                assert ref not in Mapping(published, live_schema=schema).items
            published["quarantine"][ref] = legacy
    assert validate(published, SQL, "Doris", {METRIC}, live_schema=schema)[0]["valid"]


@pytest.mark.parametrize(
    "left,right,compatible",
    [
        ("VARCHAR(32)", "BIGINT", False),
        ("unknown", "unknown", False),
        ("int", "BIGINT", True),
        ("VARCHAR(16)", "varchar(32)", True),
    ],
)
def test_join_key_type_compatibility(left, right, compatible):
    assert types_compatible(left, right) is compatible
    assert types_compatible(right, left) is compatible


def test_aggregate_and_join_types_follow_live_schema(published):
    schema = catalog_from_manifest(published)

    def changed(name, column, value, catalog=schema):
        table = catalog.tables[name]
        updated = replace(table, column_types=table.column_types | {column: value})
        return replace(catalog, tables=catalog.tables | {name: updated})

    for kind in ("VARCHAR(256)", "unknown", ""):
        live = changed(SALES, "net_sales_amt", kind)
        result, _ = validate(published, SALES_SQL, "Doris", {NET}, live_schema=live)
        assert not result["valid"] and "数值聚合" in str(result["errors"])
        finding, = check_physical_drift(published, [NET], live)
        assert finding["kind"] == "type_incompatible"
        assert finding["table_fqn"] == SALES and finding["column"] == "net_sales_amt"
        phys_sql = f"SELECT SUM(net_sales_amt) FROM {SALES} WHERE {PERIOD}"
        phys_scope = dict(table=SALES, columns=["day_num", "net_sales_amt"])
        for opts in (dict(collect_scope=True), dict(physical_scope=phys_scope)):
            phys_res, _ = validate(published, phys_sql, "Presto", set(), live_schema=live, **opts)
            assert not phys_res["valid"] and "数值聚合" in str(phys_res["errors"])
    for kind in ("bigint", "decimal(10,2)", "unknown", ""):
        live = changed(RIGHT, "terminal_id", kind)
        with pytest.raises(ValueError, match="类型"):
            declared_join(published, LEFT, RIGHT, None, live_schema=live)
    left = changed(LEFT, "terminal_id", "INT")
    live = changed(RIGHT, "terminal_id", "bigint", left)
    assert validate(published, SQL, "Doris", {METRIC}, live_schema=live)[0]["valid"]


def test_dropped_unused_dimension_does_not_block_local_grouping(published):
    items = published["evidence"]
    remote = "binding:air__terminal_android"
    metric = items[NET]
    metric["sources"].append(remote)
    metric["payload"]["supported_dimensions"].append(items[remote]["payload"]["concept_ref"])
    schema = catalog_from_manifest(published)
    live = replace(schema, tables={SALES: schema.tables[SALES]})
    sql = SALES_SQL.replace("SELECT ", "SELECT main_carrier, ") + " GROUP BY main_carrier"
    result, refs = validate(published, sql, "Doris", {NET}, live_schema=live)
    assert result["valid"] and "binding:air__sales_main" in refs and remote not in refs, result
    assert not validate(published, SQL, "Doris", {METRIC}, live_schema=live)[0]["valid"]
