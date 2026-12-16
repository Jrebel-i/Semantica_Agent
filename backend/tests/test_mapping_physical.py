"""B1 checks use the S05 parser and the same mapping examples as the ledger."""

import json
from pathlib import Path

import pytest
import yaml

from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.physical import check_physical
from semantica_agent.modules.semantics.validator import validate_zone_c_document
from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables

ROOT = Path(__file__).resolve().parents[2] / "init/c_zone"
PATH = "mappings/air.mapping.yaml"
JOIN = "join:air__ticket_terminal"


def _read(path):
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


def _air():
    rows = []
    docs = {path: _read(path) for path in (PATH, "ontology/air.yaml", "semantic/air.yaml")}
    for ds in docs[PATH]["datasets"]:
        table = ds["table_ref"]
        for index, (key, field) in enumerate(ds["fields"].items(), 1):
            column = field["column"]
            rows.append(
                dict(
                    table_name=table,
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
        payload.update({"from": "terminals", "to": "tickets"})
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
    sale = items["dataset:sales"]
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
    check_physical(items, current, before)
    if change in {"rename", "type"}:
        assert items["field:sales.refunded"].status == (
            "dangling" if change == "rename" else "incompatible"
        )
        assert items["field:sales.net_amount"].sql_eligible and sale.sql_eligible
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
    doc = _read(PATH)
    ontology = _read("ontology/air.yaml")
    peers = {"ontology/air.yaml": ontology}
    path = PATH
    if change == "order":
        entity = ontology["concepts"][1]
        entity["identify_by"] = ["plating_carrier", "main_carrier"]
        entity["relations"] = [dict(entity["relations"][0], name=k) for k in entity["identify_by"]]
        binding = doc["concept_mappings"][1]
        binding["composite_keys"] = entity["identify_by"]
        assert validate_zone_c_document(file_path=path, structured_doc=doc, peer_docs=peers).valid
        binding["composite_keys"] = list(reversed(entity["identify_by"]))
    if change == "default":
        peers["mappings/other.mapping.yaml"] = {
            "layer": "mapping",
            "joins": [dict(doc["joins"][0], ref="join:air__other")],
        }
    if change == "pair":
        doc["joins"][0]["join_keys"].append({"from": "terminal_id", "to": "os"})
    if change == "predicate":
        doc["concept_mappings"][0]["filter_predicate"] = "terminal_id = 'android'"
    if change == "required_filter":
        peers[PATH] = doc
        path = "semantic/air.yaml"
        doc = _read(path)
        doc["metrics"][0]["required_filters"] = ["terminal_id IS NOT NULL"]
    result = validate_zone_c_document(file_path=path, structured_doc=doc, peer_docs=peers)
    assert not result.valid


def test_absent_table_never_falls_back_to_previous_schema():
    items, rows = _air()
    before = _tables(rows)
    sales = items["dataset:sales"]
    current = dict(before)
    del current[sales.table_ref]
    check_physical(items, current, before)
    for item in (sales, items["field:sales.os_type"], items["binding:air__sales_android"]):
        assert item.status == "dangling" and not item.sql_eligible
        assert not item.columns and not item.schema_core_hash


def test_nested_sum_cannot_bypass_numeric_check():
    items, rows = _air()
    metric = items["metric:air__net_ticket_cnt"]
    metric.payload["expression"]["sql"] = "SUM(COALESCE(os_type, 0))"
    check_physical(items, _tables(rows), {})
    assert metric.status == "incompatible"


def test_ambiguous_identity_relation_rejected():
    path = "ontology/air.yaml"
    doc = _read(path)
    rels = doc["concepts"][1]["relations"]
    rels.append(dict(rels[0], target="concept:channel__android_native_client"))
    outcome = validate_zone_c_document(file_path=path, structured_doc=doc)
    assert not outcome.valid


def test_unknown_multikey_binding_order_never_counts_as_evidence():
    items, rows = _air()
    concept = items["concept:air__plating_carrier"].payload
    concept["identify_by"].append("other_identifier")
    concept["relations"].append(dict(concept["relations"][0], name="other_identifier"))
    binding = items["binding:air__sales_plating"]
    binding.payload["composite_keys"].append("main_carrier")
    check_physical(items, _tables(rows), {})
    assert binding.status == "unverified" and not binding.sql_eligible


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
    path = "ontology/time.yaml"
    doc = dict(
        layer="ontology",
        template_version=3,
        concepts=[
            dict(
                ref="concept:air__finished_time",
                concept_type="ValueType",
                display_name="完成时间",
                description="明细完成时间",
                extends=logical,
                origin="manual",
            )
        ],
    )
    assert validate_zone_c_document(file_path=path, structured_doc=doc, peer_docs={}).valid
    table = "hive.dm.test_orders"
    mapping = dict(
        layer="mapping",
        template_version=1,
        ref="mapping:air__orders",
        approval_policy="manual_required",
        datasets=[
            dict(
                name="orders",
                table_ref=table,
                grain=["id"],
                fields={k: dict(column=k) for k in ("id", "finished_time")},
            )
        ],
        concept_mappings=[
            dict(
                ref="binding:air__finished_time",
                concept_ref="concept:air__finished_time",
                dataset="orders",
                field="finished_time",
            )
        ],
    )
    items = build_assets({path: doc, PATH: mapping})
    rows = [
        dict(table_name=table, column_name="id", seq_no=1, data_type="BIGINT"),
        dict(table_name=table, column_name="finished_time", seq_no=2, data_type=physical),
    ]
    check_physical(items, _tables(rows), {})
    assert items["binding:air__finished_time"].sql_eligible is eligible
