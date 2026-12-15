"""Reverse dependencies and batch impact at logical-field granularity."""

from pathlib import Path

import pytest

from semantica_agent.modules.semantics.batch_validator import (
    BaselineFileRecord,
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.validator import load_strict_yaml

MAPPING = "mappings/air.mapping.yaml"
SEMANTIC = "semantic/air.yaml"
REFUNDS = [
    "metric:air__net_ticket_cnt",
    "metric:air__refund_ticket_cnt",
    "metric:air__refund_ticket_ratio",
]


@pytest.fixture
def baseline():
    root = Path(__file__).resolve().parents[2] / "init/c_zone"
    files = {}
    for path in (MAPPING, SEMANTIC, "ontology/air.yaml"):
        content = (root / path).read_text(encoding="utf-8")
        files[path] = BaselineFileRecord(path, content, "baseline", load_strict_yaml(content))
    return files


def update_mapping(baseline, replacement):
    content = baseline[MAPPING].yaml_content.replace("{column: refund_ticket_cnt}", replacement)
    return validate_zone_c_batch_overlay(
        baseline_files=baseline,
        project_type="warehouse",
        changes=[BatchFileChangeInput(MAPPING, "update", content)],
    )


def test_remap_affects_only_consumers_of_refunded(baseline):
    result = update_mapping(baseline, "{column: refund_ticket_cnt_new}")
    assert result.valid, result.issues
    assert result.impact_summary["affected_metrics"] == REFUNDS
    assert [item["ref"] for item in result.impact_summary["changed_keys"]] == [
        "field:sales.refunded"
    ]


def test_invalid_aggregation_locates_unedited_atomic_and_derived_metrics(baseline):
    result = update_mapping(
        baseline, "{column: refund_ticket_cnt, extended_metadata: {default_aggregation: none}}"
    )
    assert not result.valid
    assert result.impact_summary["affected_metrics"] == REFUNDS
    assert {issue.target_ref for issue in result.issues if issue.unedited_downstream} >= {
        "metric:air__refund_ticket_cnt",
        "metric:air__refund_ticket_ratio",
    }


def test_graph_keeps_bindings_scoped_and_traces_join_partition(baseline):
    from semantica_agent.modules.semantics.dependencies import impact_refs, link_dependencies
    from semantica_agent.modules.semantics.mapping_types import build_assets

    items = build_assets({path: rec.structured_doc for path, rec in baseline.items()})
    for asset in items.values():
        if asset.kind in {"dataset", "field", "binding"}:
            asset.sql_eligible = True
    for ref in ("field:sales.refunded", "binding:air__terminal_android"):
        items[ref].status = "dangling"
        items[ref].sql_eligible = False
    link_dependencies(items)
    assert impact_refs(items, "field:sales.refunded") == REFUNDS
    for ref in REFUNDS:
        assert items[ref].status == "dangling"
        assert not items[ref].sql_eligible
    assert items["metric:air__net_sales_amt"].sql_eligible
    assert not items["binding:air__terminal_android"].affected_metrics
    assert items["binding:air__sales_android"].affected_metrics == [
        "metric:air__net_sales_amt",
        "metric:air__net_ticket_cnt",
    ]
    assert set(REFUNDS) <= set(impact_refs(items, "field:sales.os_type"))
    assert "join:air__ticket_terminal" in impact_refs(items, "field:terminals.day_num")
    assert "binding:air__sales_main" in impact_refs(items, "concept:air__carrier_code")
    assert "concept:air__main_carrier" not in impact_refs(items, "template:mapping")
    assert "metric:air__refund_ticket_ratio" in impact_refs(items, "template:mapping")


def test_changed_identifier_locates_unedited_binding_and_metrics(baseline):
    path = "ontology/air.yaml"
    content = (
        baseline[path]
        .yaml_content.replace(
            "identify_by: [carrier_code]",
            "identify_by: [carrier_code, other_code]",
            1,
        )
        .replace(
            "      - {name: alternative,",
            "      - {name: other_code, type: identified-by, "
            "target: 'concept:air__carrier_code', verbalizes: 二级标识。}\n"
            "      - {name: alternative,",
        )
    )
    result = validate_zone_c_batch_overlay(
        baseline_files=baseline,
        project_type="warehouse",
        changes=[BatchFileChangeInput(path, "update", content)],
    )
    assert not result.valid
    broken = {issue.target_ref for issue in result.issues if issue.unedited_downstream}
    assert "binding:air__sales_plating" in broken
    assert "binding:air__sales_main" not in broken
    assert set(REFUNDS) <= broken


def test_malformed_unedited_baseline_returns_issues_without_partial_impact(baseline):
    content = baseline[SEMANTIC].yaml_content.replace("    expression: {sql: SUM(refunded)}\n", "")
    baseline[SEMANTIC] = BaselineFileRecord(
        SEMANTIC, content, "baseline", load_strict_yaml(content)
    )
    result = update_mapping(baseline, "{column: refund_ticket_cnt_new}")
    assert not result.valid
    assert any(issue.code == "SEMANTIC_SCHEMA_VIOLATION" for issue in result.issues)
    assert not result.impact_summary


def test_function_named_field_and_excluded_dimensions_are_tracked(baseline):
    from semantica_agent.modules.semantics.dependencies import index_dependencies
    from semantica_agent.modules.semantics.mapping_types import build_assets

    items = build_assets({k: v.structured_doc for k, v in baseline.items()})
    metric = items["metric:air__refund_ticket_cnt"]
    metric.payload["expression"]["sql"] = "SUM(count)"
    metric.payload["unsupported_dimensions"] = ["concept:air__carrier_code"]
    index_dependencies(items)
    assert "field:sales.count" in metric.sources
    assert metric.ref in items["concept:air__carrier_code"].reverse_refs
