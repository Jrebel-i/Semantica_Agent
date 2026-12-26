"""B1 checks use the S05 parser and the same mapping examples as the ledger."""

import json
from copy import deepcopy
from itertools import combinations, product

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from native_air import MAPPING, MODEL, ONTOLOGY, air_tree

from semantica_agent.modules.semantics.dependencies import impact_refs, link_dependencies
from semantica_agent.modules.semantics.mapping_types import MappingAsset, build_assets
from semantica_agent.modules.semantics.native import JoinData, Segment, validate_tree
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
    base, rows = _air()
    tables = _tables(rows)
    for function, field, template, variant in product(
        ("SUM", "AVG"),
        ("issued", "os_type"),
        (
            "{}",
            "COALESCE({}, 0)",
            "IF(os_type = 'issued', {}, 0)",
            "CASE WHEN os_type = 'issued' THEN {} ELSE 0 END",
        ),
        (False, True),
    ):
        items = deepcopy(base)
        metric = items["metric:air__net_ticket_cnt"]
        sql = f"{function}({template.format(field)})"
        if variant:
            metric.payload["metric_variants"] = [dict(sql=sql)]
        else:
            metric.payload["expression"]["sql"] = sql
        check_physical(items, tables, {})
        assert metric.status == ("incompatible" if field == "os_type" else "valid"), sql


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


def test_timestamp_precision_and_zone_never_convert_a_date_binding():
    original, rows = _air()
    tables = _tables(rows)
    table = tables[original["dataset:air.sales"].table_ref]
    columns = json.loads(table.columns_json)
    os_type = next(c for c in columns if c["column_name"] == "os_type")
    for logical, precision, suffix in product(
        ("Timestamp", "Date"),
        ("", "(0)", " (3)", "(6)", "(9)"),
        ("", " with time zone", " without time zone"),
    ):
        items = {r: v.model_copy(deep=True) for r, v in original.items()}
        items["concept:channel__android_native_client"].payload["extends"] = [logical]
        os_type["data_type"] = f" TIMESTAMP{precision}{suffix} "
        table.columns_json = json.dumps(columns)
        check_physical(items, tables, {})
        eligible = logical == "Timestamp" and not suffix
        assert items["binding:air__sales_android"].sql_eligible is eligible


def test_only_complete_unique_grain_and_distinct_join_pairs_can_reach_verification():
    original, rows = _air()
    tables = _tables(rows)
    sale = original["dataset:air.sales"]
    keys = sale.payload["grain"]
    table = tables[sale.table_ref]
    complete = set(json.loads(table.grain_candidates_json))
    for size in range(len(keys) + 1):
        for subset in combinations(keys, size):
            for candidate in (list(subset), list(reversed(subset)), [*subset, *subset[:1]]):
                items = {r: v.model_copy(deep=True) for r, v in original.items()}
                items[sale.ref].payload["grain"] = candidate
                check_physical(items, tables, {})
                accepted = set(candidate) == complete and len(candidate) == len(complete)
                assert items[sale.ref].sql_eligible is accepted
                assert items["binding:air__sales_android"].sql_eligible is accepted
    for repeat, alignment in product(range(4), (False, True)):
        items = {r: v.model_copy(deep=True) for r, v in original.items()}
        payload = items[JOIN].payload
        payload["join_keys"] *= repeat
        if not alignment:
            del payload["partition_alignment"]
        checked = []
        check_physical(items, tables, {}, verify_join=checked.append)
        assert bool(checked) == (repeat == 1 and alignment)


def test_segment_and_join_identifiers_fit_the_entity_ledger():
    for cls, prefix, values in (
        (Segment, "segment:a__", dict(display_name="切片", dataset="a", filter_predicate="a=1")),
        (JoinData, "join:a__", dict(schema_version=1, is_default_join=True)),
    ):
        for size in (len(prefix) + 1, 159, 160, 161, 192, 193, 256):
            ref = prefix + "a" * (size - len(prefix))
            if size <= 160:
                assert cls(ref=ref, **values).ref == ref
            else:
                with pytest.raises(ValueError, match="160"):
                    cls(ref=ref, **values)


def _dependency(ref, **payload):
    return MappingAsset(
        ref=ref,
        name=ref,
        kind=ref.split(":")[0],
        payload=payload,
        file_path="test.yaml",
        yaml_content="",
    )


@settings(derandomize=True, max_examples=80)
@given(
    arcs=st.sets(st.tuples(st.integers(0, 3), st.integers(0, 4))),
    dependencies=st.sets(st.tuples(st.integers(0, 2), st.integers(0, 4))),
    retired=st.booleans(),
)
def test_affected_metrics_match_reachability_with_cycles_and_missing_refs(
    arcs, dependencies, retired
):
    concepts = [f"concept:{i}" for i in range(5)]
    metrics = [f"metric:{i}" for i in range(3)]
    items = {
        c: _dependency(c, relations=[dict(target=concepts[j]) for k, j in arcs if i == k])
        for i, c in enumerate(concepts[:-1])
    }
    for i, metric in reversed(list(enumerate(metrics))):
        items[metric] = _dependency(
            metric,
            unsupported_dimensions=[concepts[j] for k, j in dependencies if i == k],
            depends_on_metrics=metrics[:i],
        )
    if retired:
        items[metrics[0]].payload["deprecated"] = dict(reason="历史定义")
    closure = {(concepts[i], concepts[j]) for i, j in arcs if j < 4}
    closure |= {(metrics[i], concepts[j]) for i, j in dependencies if j < 4}
    closure |= {(metrics[i], m) for i in range(3) for m in metrics[:i]}
    for via in items:
        closure |= {(a, d) for a, b in closure for c, d in closure if b == via == c}
    for include in (True, False, True):
        link_dependencies(items, include_impact=include)
        for key, item in items.items():
            impacted = sorted(a for a, b in closure if a != b == key)
            assert impact_refs(items, key) == impacted
            assert item.affected_metrics == [r for r in impacted if r in metrics]


def test_a_shared_dependency_chain_has_linear_asset_reads():
    class Assets(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return super().__getitem__(key)

    for size in (4, 32, 256):
        refs = [f"concept:{i}" for i in range(size)]
        items = Assets(
            {
                r: _dependency(r, relations=[dict(target=refs[i - 1])] if i else [])
                for i, r in enumerate(refs)
            }
        )
        items["metric:last"] = _dependency("metric:last", unsupported_dimensions=[refs[-1]])
        link_dependencies(items)
        assert items[refs[0]].affected_metrics == ["metric:last"]
        assert items.reads <= size * 10
