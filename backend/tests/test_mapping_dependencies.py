"""Reverse dependencies and batch impact at logical-field granularity."""

from copy import deepcopy
from itertools import product

import pytest
import yaml
from native_air import ONTOLOGY, air_docs

from semantica_agent.modules.semantics.batch_validator import (
    BaselineFileRecord,
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.validator import load_strict_yaml

MAPPING = "mappings/air.mapping.yaml"
SEMANTIC = "semantic_models/air.semantic_model.yaml"
REFUNDS = [
    "metric:air__net_ticket_cnt",
    "metric:air__refund_ticket_cnt",
    "metric:air__refund_ticket_ratio",
]


@pytest.fixture
def baseline():
    files = {}
    for path, content in air_docs().items():
        files[path] = BaselineFileRecord(path, content, "baseline", load_strict_yaml(content))
    return files


def update_mapping(baseline, replacement):
    content = baseline[SEMANTIC].yaml_content.replace("sql: refund_ticket_cnt", replacement)
    return validate_zone_c_batch_overlay(
        baseline_files=baseline,
        project_type="warehouse",
        changes=[BatchFileChangeInput(SEMANTIC, "update", content)],
    )


def test_remap_affects_only_consumers_of_refunded(baseline):
    result = update_mapping(baseline, "sql: refund_ticket_cnt_new")
    assert result.valid, result.issues
    assert result.impact_summary["affected_metrics"] == REFUNDS
    assert [item["ref"] for item in result.impact_summary["changed_keys"]] == [
        "field:air.sales.refunded"
    ]


def test_invalid_aggregation_locates_removed_field(baseline):
    result = update_mapping(baseline, "sql: SUM(refund_ticket_cnt)")
    assert not result.valid and result.issues[0].file_path == SEMANTIC
    assert "fields" in result.issues[0].path


def test_graph_keeps_bindings_scoped_and_traces_join_partition(baseline):
    from semantica_agent.modules.semantics.dependencies import impact_refs, link_dependencies
    from semantica_agent.modules.semantics.mapping_types import build_assets

    items = build_assets({path: rec.structured_doc for path, rec in baseline.items()})
    for asset in items.values():
        if asset.kind in {"dataset", "field", "binding"}:
            asset.sql_eligible = True
    for ref in ("field:air.sales.refunded", "binding:air__terminal_android"):
        items[ref].status = "dangling"
        items[ref].sql_eligible = False
    link_dependencies(items)
    assert impact_refs(items, "field:air.sales.refunded") == REFUNDS
    for ref in REFUNDS:
        assert items[ref].status == "dangling"
        assert not items[ref].sql_eligible
    assert items["metric:air__net_sales_amt"].sql_eligible
    assert not items["binding:air__terminal_android"].affected_metrics
    assert items["binding:air__sales_android"].affected_metrics == [
        "metric:air__net_sales_amt",
        "metric:air__net_ticket_cnt",
    ]
    assert set(REFUNDS) <= set(impact_refs(items, "field:air.sales.os_type"))
    assert "join:air__ticket_terminal" in impact_refs(items, "field:air.terminals.day_num")
    assert "binding:air__sales_main" in impact_refs(items, "concept:air__carrier_code")
    assert "concept:air__main_carrier" not in impact_refs(items, "template:mapping")
    assert "metric:air__refund_ticket_ratio" in impact_refs(items, "template:mapping")


def test_changed_identifier_locates_unedited_binding_and_metrics(baseline):
    path = ONTOLOGY
    doc = load_strict_yaml(baseline[path].yaml_content)
    entity = doc["ontology"][1]
    entity["identify_by"].append("other_code")
    entity["relationships"].append(dict(deepcopy(entity["relationships"][0]), name="other_code"))
    content = yaml.safe_dump(doc, allow_unicode=True)
    result = validate_zone_c_batch_overlay(
        baseline_files=baseline,
        project_type="warehouse",
        changes=[BatchFileChangeInput(path, "update", content)],
    )
    assert not result.valid
    assert any(
        i.unedited_downstream and i.file_path == MAPPING and "concept_mappings" in i.path
        for i in result.issues
    ), result.issues


def test_malformed_unedited_baseline_returns_issues_without_partial_impact(baseline):
    content = baseline[SEMANTIC].yaml_content.replace("sql: SUM(refunded)", "sql: null")
    baseline[SEMANTIC] = BaselineFileRecord(
        SEMANTIC, content, "baseline", load_strict_yaml(content)
    )
    result = update_mapping(baseline, "sql: refund_ticket_cnt_new")
    assert not result.valid
    assert any(issue.code == "SEMANTIC_SCHEMA_VIOLATION" for issue in result.issues)
    assert not result.impact_summary


def test_function_named_field_and_excluded_dimensions_are_tracked(baseline):
    from semantica_agent.modules.semantics.dependencies import index_dependencies
    from semantica_agent.modules.semantics.mapping_types import build_assets

    items = build_assets({k: v.structured_doc for k, v in baseline.items()})
    metric = items["metric:air__refund_ticket_cnt"]
    metric.payload["unsupported_dimensions"] = ["concept:air__carrier_code"]
    for function, field, template in product(
        ("SUM", "COUNT", "AVG", "MIN", "MAX"),
        ("count", "avg", "min", "sum", "max"),
        ("{}", "COALESCE({}, 0)", "IF(os_type = 'not_a_column', {}, 0)"),
    ):
        metric.payload["expression"]["sql"] = f"{function}({template.format(field)})"
        index_dependencies(items)
        fields = {f"field:air.sales.{field}", "field:air.sales.day_num"}
        if template.startswith("IF"):
            fields.add("field:air.sales.os_type")
        assert {s for s in metric.sources if s.startswith("field:")} == fields
        assert metric.ref in items["concept:air__carrier_code"].reverse_refs
