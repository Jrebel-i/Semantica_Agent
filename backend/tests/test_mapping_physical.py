"""B1 checks use the S05 parser and the same mapping examples as the ledger."""

import json

import pytest
from native_air import MAPPING, MODEL, ONTOLOGY, air_tree

from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import validate_tree
from semantica_agent.modules.semantics.physical import check_physical
from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables

JOIN = "join:air__ticket_terminal"


def _air():
    rows = []
    docs = air_tree()
    assert not list(validate_tree(docs, "warehouse"))
    for ds in docs[MODEL]["datasets"]:
        table = ds["source"]
        grain = ds["nonportable_extensions"][0]["data"]["grain"]
        physical = [f["expression"]["sql"] for f in ds["fields"] if f["name"] in grain]
        for index, field in enumerate(ds["fields"], 1):
            key = field["name"]
            column = field["expression"]["sql"]
            rows.append(
                dict(
                    table_name=table,
                    grain=physical,
                    column_name=column,
                    seq_no=10001 if key == "day_num" else index,
                    data_type="BIGINT" if key in {"issued", "refunded", "net_amount"} else "STRING",
                )
            )
    return build_assets(docs), rows


def _tables(rows):
    return {
        t.table_fqn: ZoneBTableSnapshot(
            table_fqn=t.table_fqn,
            query_policy=t.query_policy,
            schema_core_hash=t.schema_core_hash,
            columns_json=json.dumps(t.columns),
            partition_columns_json=json.dumps(t.partition_columns),
            grain_candidates_json=json.dumps(t.grain_candidates),
            b1_ossie_yaml=t.b1_ossie_yaml,
        )
        for t in parse_zone_b_tables(raw_rows=rows, whitelist=["hive"])
    }


@pytest.mark.parametrize("missing", ["dataset", "snapshot"])
def test_unproven_grain_disables_dataset_and_binding(missing):
    items, rows = _air()
    tables = _tables(rows)
    ds = items["dataset:air.sales"]
    if missing == "dataset":
        ds.payload["grain"] = []
    else:
        tables[ds.table_ref].grain_candidates_json = "[]"
    check_physical(items, tables, {})
    assert ds.status == "unverified" and not ds.sql_eligible
    assert not items["binding:air__sales_android"].sql_eligible


def test_air_resolves_logical_names_but_never_assumes_uniqueness():
    items, rows = _air()
    tables = _tables(rows)
    check_physical(items, tables, {})
    binding = items["binding:air__sales_android"]
    assert binding.sql_eligible and binding.column == "os_type"
    assert binding.schema_core_hash == tables[binding.table_ref].schema_core_hash
    assert items["binding:air__terminal_android"].column == "os_platform_code"
    assert items[JOIN].status == "unverified" and not items[JOIN].sql_eligible
    assert "唯一" in " ".join(items[JOIN].issues)


@pytest.mark.parametrize(
    "change", ["one_to_one", "reverse", "missing_partition", "wrong_partition", "type"]
)
def test_join_rejects_incomplete_or_incompatible_pairs(change):
    items, rows = _air()
    payload = items[JOIN].payload
    if change == "one_to_one":
        payload["cardinality"] = "OneToOne"
    elif change == "reverse":
        payload.update({"from": "air.terminals", "to": "air.tickets"})
    elif change == "missing_partition":
        del payload["partition_alignment"]
    elif change == "wrong_partition":
        payload["partition_alignment"]["from"] = "order_id"
    else:
        for row in rows:
            if (
                row["table_name"].endswith("dim_client_terminal")
                and row["column_name"] == "terminal_id"
            ):
                row["data_type"] = "BIGINT"
    check_physical(items, _tables(rows), {})
    assert items[JOIN].status == "incompatible" and not items[JOIN].sql_eligible


@pytest.mark.parametrize("change", ["rename", "type", "policy", "key", "corrupt"])
def test_field_drift_is_local_and_never_repaired_by_short_table_name(change):
    items, rows = _air()
    before = _tables(rows)
    sale = items["dataset:air.sales"]
    row = next(r for r in rows if r["column_name"] == "refund_ticket_cnt")
    rows.append({**row, "table_name": sale.table_ref.replace("air_dw", "other")})
    if change == "rename":
        row["column_name"] = "refund_ticket_count"
    if change == "type":
        row["data_type"] = "STRING"
    current = _tables(rows)
    table = current[sale.table_ref]
    if change == "policy":
        table.query_policy = "lineage_only"
    if change == "key":
        table.grain_candidates_json = '["day_num"]'
    if change == "corrupt":
        table.columns_json = "not JSON"
    check_physical(
        items, current, {i.ref: before[i.table_ref] for i in items.values() if i.kind == "dataset"}
    )
    if change in {"rename", "type"}:
        assert items["field:air.sales.refunded"].status == (
            "dangling" if change == "rename" else "incompatible"
        )
        assert items["field:air.sales.net_amount"].sql_eligible and sale.sql_eligible
    else:
        assert not sale.sql_eligible and not items["binding:air__sales_android"].sql_eligible


def test_b1_non_numeric_initial_type_blocks_sum_without_previous_batch():
    items, rows = _air()
    next(r for r in rows if r["column_name"] == "refund_ticket_cnt")["data_type"] = "STRING"
    check_physical(items, _tables(rows), {})
    for ref in ["metric:air__refund_ticket_cnt", "metric:air__net_ticket_cnt"]:
        assert items[ref].status == "incompatible"


@pytest.mark.parametrize("change", ["order", "default", "pair", "predicate", "required_filter"])
def test_static_mapping_invariants(change):
    docs = air_tree()
    mapping = docs[MAPPING]["nonportable_extensions"][0]["data"]
    model = docs[MODEL]
    join = model["relationships"][0]
    if change == "order":
        mapping["bindings"][1]["relationship_path"] = ["wrong"]
    if change == "default":
        from copy import deepcopy

        duplicate = deepcopy(join)
        duplicate["name"] = "other"
        duplicate["nonportable_extensions"][0]["data"]["ref"] = "join:air__other"
        model["relationships"].append(duplicate)
        items = build_assets(docs)
        check_physical(items, _tables(_air()[1]), {})
        assert not items[JOIN].sql_eligible and not items["join:air__other"].sql_eligible
        return
    if change == "pair":
        join["from_columns"].append("terminal_id")
    if change == "predicate":
        mapping["bindings"][0]["filter_predicate"] = "terminal_id = 'android'"
    if change == "required_filter":
        model["datasets"][0]["metrics"][0]["nonportable_extensions"][0]["data"][
            "required_filters"
        ] = ["terminal_id IS NOT NULL"]
    assert list(validate_tree(docs, "warehouse"))


def test_absent_table_never_falls_back_to_previous_schema():
    items, rows = _air()
    before = _tables(rows)
    sales = items["dataset:air.sales"]
    current = dict(before)
    del current[sales.table_ref]
    check_physical(
        items, current, {i.ref: before[i.table_ref] for i in items.values() if i.kind == "dataset"}
    )
    for item in (sales, items["field:air.sales.os_type"], items["binding:air__sales_android"]):
        assert item.status == "dangling" and not item.sql_eligible
        assert not item.columns and not item.schema_core_hash


def test_nested_sum_cannot_bypass_numeric_check():
    items, rows = _air()
    metric = items["metric:air__net_ticket_cnt"]
    metric.payload["expression"]["sql"] = "SUM(COALESCE(os_type, 0))"
    check_physical(items, _tables(rows), {})
    assert metric.status == "incompatible"


def test_ambiguous_identity_relation_rejected():
    docs = air_tree()
    rels = docs[ONTOLOGY]["ontology"][1]["relationships"]
    rels.append(dict(rels[0], roles=[dict(concept="AndroidNativeClient")]))
    assert list(validate_tree(docs, "warehouse"))


def test_unknown_multikey_binding_order_never_counts_as_evidence():
    items, rows = _air()
    concept = items["concept:air__plating_carrier"].payload
    concept["identify_by"].append("other_identifier")
    concept["relations"].append(dict(concept["relations"][0], name="other_identifier"))
    binding = items["binding:air__sales_plating"]
    binding.payload["composite_keys"].append("main_carrier")
    check_physical(items, _tables(rows), {})
    assert binding.status == "incompatible" and not binding.sql_eligible


@pytest.mark.parametrize(
    ("logical", "physical", "eligible"),
    [
        ("Timestamp", "timestamp", True),
        ("Timestamp", "timestamp(6)", True),
        ("Timestamp", "date", False),
        ("Date", "timestamp", False),
        ("Timestamp", "timestamp(6) with time zone", False),
    ],
)
def test_timestamp_binding_keeps_date_and_timezone_distinct(logical, physical, eligible):
    docs = air_tree()
    docs[ONTOLOGY]["ontology"][-1]["extends"] = [logical]
    assert not list(validate_tree(docs, "warehouse"))
    items, rows = _air()
    items = build_assets(docs)
    next(row for row in rows if row["column_name"] == "os_type")["data_type"] = physical
    check_physical(items, _tables(rows), {})
    assert items["binding:air__sales_android"].sql_eligible is eligible
