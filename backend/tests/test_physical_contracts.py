"""Contract drift is scoped to reviewed dependencies."""

import json
from copy import deepcopy

import pytest
from test_mapping_physical import _air, _tables

from semantica_agent.modules.semantics.physical_contracts import (
    build_dataset_contract_projection,
    compute_grain_contract_hash,
    evaluate_physical_contract,
)


def test_grain_identity_only_tracks_ordered_key_and_partition_constraints():
    columns = [
        dict(column_name=name, data_type="INT", is_nullable=False,
             partition_status="partition" if name == "dt" else "non_partition")
        for name in ("a", "b", "dt", "x")
    ]

    def fingerprint(keys=("a", "b"), parts=("dt",)):
        return compute_grain_contract_hash(keys, columns, parts)

    original = fingerprint()
    columns.reverse()
    columns[0].update(data_type="timestamp")
    columns[-1].update(seq_no=99, comment="changed")
    assert original == fingerprint()
    columns[0]["primary_key"] = True
    assert original == fingerprint()
    assert original != fingerprint(keys=("b", "a"))
    with pytest.raises(ValueError):
        fingerprint(parts=())
    columns[-1]["partition_status"] = "partition"
    assert fingerprint(parts=("dt", "a")) == fingerprint(parts=("a", "dt")) != original
    columns[-1]["partition_status"] = "non_partition"
    for name in ("a", "b", "dt"):
        col = next(c for c in columns if c["column_name"] == name)
        for key, value in (("data_type", "string"), ("is_nullable", True)):
            old = col[key]
            col[key] = value
            assert fingerprint() != original
            col[key] = old
    partition = next(c for c in columns if c["column_name"] == "dt")
    partition["is_nullable"] = None
    with pytest.raises(ValueError):
        fingerprint()
    partition["is_nullable"] = False
    for key in ("partition_status", "data_type"):
        old = columns[-1][key]
        columns[-1][key] = "unknown"
        with pytest.raises(ValueError):
            fingerprint()
        columns[-1][key] = old
    columns.pop()
    with pytest.raises(ValueError):
        fingerprint()


@pytest.mark.parametrize("damage", ["name", "duplicate", "structure"])
def test_formal_b1_rejects_malformed_columns_in_both_checks(damage):
    from semantica_agent.modules.semantics.physical import check_physical

    items, rows = _air()
    tables = _tables(rows)
    ds = items["dataset:air.sales"]
    table = tables[ds.table_ref]
    contract = build_dataset_contract_projection(ds, table)
    columns = json.loads(table.columns_json)
    if damage == "name":
        columns[0]["name"] = columns[0].pop("column_name")
    elif damage == "duplicate":
        columns.append(columns[0])
    else:
        columns = {"columns": columns}
    table.columns_json = json.dumps(columns)
    assert not evaluate_physical_contract(contract, table).sql_eligible
    check_physical(items, tables, {})
    assert not ds.sql_eligible and ds.status == "unverified"


def test_required_join_needs_a_verified_boolean():
    items, rows = _air()
    ds = items["dataset:air.sales"]
    table = _tables(rows)[ds.table_ref]
    contract = dict(build_dataset_contract_projection(ds, table), required_joins=["j"])
    for value in (True, False, 1, "yes", {"revoked": True}, None):
        result = evaluate_physical_contract(contract, table, join_proofs={"j": value})
        assert result.sql_eligible is (value is True)


def test_projection_is_detached_and_assessment_distinguishes_effects():
    items, rows = _air()
    ds = items["dataset:air.sales"]
    table = _tables(rows)[ds.table_ref]
    original = deepcopy(ds.payload)
    contract = build_dataset_contract_projection(ds, table)
    assert ds.payload == original
    assert contract["grain"] == [original["fields"][key]["column"] for key in original["grain"]]
    assert contract["contract_version"] == 1
    assert evaluate_physical_contract(contract, table).sql_eligible
    table.lineage_hash = "x" * 64
    assessment = evaluate_physical_contract(contract, table)
    assert assessment.sql_eligible and assessment.findings[0].severity == "diagnostic"
    table.grain_candidates_json = "[]"
    assert any(f.severity == "proof" for f in evaluate_physical_contract(contract, table).findings)
    proof = dict(source="verified_declaration", columns=contract["grain"])
    assert not evaluate_physical_contract(contract, table, proof).sql_eligible
    manual = build_dataset_contract_projection(ds, table)
    assert evaluate_physical_contract(manual, table, proof).sql_eligible
    table.query_policy = "lineage_only"
    assert evaluate_physical_contract(contract, table, proof).findings[0].severity == "policy"
    table.query_policy = "queryable"
    table.columns_json = "broken"
    assert evaluate_physical_contract(contract, table, proof).findings[0].severity == "unknown"
    assert evaluate_physical_contract(contract, None).findings[0].severity == "hard"


@pytest.mark.parametrize(
    ("after", "severity", "effect"), [("bigint", "soft", "allow"), ("string", "hard", "block")]
)
def test_type_drift(after, severity, effect):
    items, rows = _air()
    ds = items["dataset:air.sales"]
    table = _tables(rows)[ds.table_ref]
    columns = json.loads(table.columns_json)
    columns[0]["data_type"] = "int"
    table.columns_json = json.dumps(columns)
    contract = build_dataset_contract_projection(ds, table)
    columns[0]["data_type"] = after
    table.columns_json = json.dumps(columns)
    assessment = evaluate_physical_contract(contract, table)
    assert assessment.execution_effect == effect
    assert assessment.findings[0].severity == severity
