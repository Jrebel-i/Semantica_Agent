"""Exercise the offline reference with the production admission code."""

import hashlib
import json
from pathlib import Path

import pytest

from semantica_agent.modules.semantics import native
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.modules.semantics.validator import load_strict_yaml

WEB = Path(__file__).resolve().parents[2] / "web/src"
RESOURCE = WEB / "generated/ossieContract.generated.json"


@pytest.fixture
def contract():
    assert RESOURCE.is_file(), "Missing checked-in offline contract"
    return json.loads(RESOURCE.read_bytes())


def test_pinned_sources(contract):
    assert contract["revision"] == native.REVISION
    assert contract["version"] == "0.3.0.dev0"
    assert set(contract["schemas"]) == set(native.SCHEMAS)
    for layer, (path, digest) in native.SCHEMAS.items():
        entry = contract["schemas"][layer]
        raw = (native.ROOT / path).read_bytes()
        assert entry["path"] == path
        assert entry["text"].encode() == raw
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"] == digest
        assert entry["required"] == json.loads(raw)["required"]
    for name in ("LICENSE", "NOTICE"):
        assert contract[name].encode() == (native.ROOT / name).read_bytes()


@pytest.fixture
def tree(contract):
    templates = contract["templates"]
    assert set(templates) == {*native.SCHEMAS, "knowledge"}
    return {
        item["path"]: (
            parse_topic(item["path"], item["text"])
            if item["path"].endswith(".md")
            else load_strict_yaml(item["text"])
        )
        for item in templates.values()
    }


def test_admit_complete_candidates(tree):
    assert len(tree) == 4
    assert not list(native.validate_tree(tree, "warehouse"))
    assert list(native.validate_tree(tree, "knowledge_only"))
    public = {k: v for k, v in tree.items() if k.startswith(("ontology/", "knowledge/"))}
    assert not list(native.validate_tree(public, "knowledge_only"))
    root = WEB / "components/adp"
    adp = {
        p.relative_to(root).as_posix(): load_strict_yaml(p.read_text())
        for p in root.rglob("*.yaml")
    }
    assert len(adp) >= 3
    assert not list(native.validate_tree(adp, "warehouse"))


def test_pending_metric_keeps_scenario_reference_on_promotion(tree):
    ontology = tree["ontology/air.ontology.yaml"]
    ref = "metric:air__margin"
    scenario = {
        "ref": "scenario:air__orders",
        "display_name": "订单分析",
        "description": "订单盈利情况",
        "metric_groups": [{"name": "收益", "metrics": [ref]}],
    }
    pending = {
        "ref": ref,
        "display_name": "利润率",
        "business_formula": "利润合计除以收入合计",
        "pending_reason": "缺少成本来源",
    }
    data = {"schema_version": 1, "scenarios": [scenario], "pending_metrics": [pending]}
    ontology["annotations"] = {"semantica": data}
    assert not list(native.validate_tree(tree, "warehouse"))
    del data["pending_metrics"]
    assert any("metric_groups" in loc for _, loc, _ in native.validate_tree(tree, "warehouse"))
    dataset = tree["semantic_models/air_order.semantic_model.yaml"]["datasets"][0]
    dataset["fields"].extend(
        {"name": field, "expression": {"sql": field}} for field in ("profit", "income")
    )
    dataset["metrics"] = [
        {
            "name": "margin",
            "display_name": pending["display_name"],
            "description": pending["business_formula"],
            "expression": {"sql": "SUM(profit) / SUM(income)"},
            "nonportable_extensions": [
                {"vendor_name": "SEMANTICA", "data": {"schema_version": 1, "ref": ref}}
            ],
        }
    ]
    assert not list(native.validate_tree(tree, "warehouse"))


@pytest.mark.parametrize("field", ["version", "schema_version", "ontology_ref", "unknown"])
def test_reject_invalid_candidate(tree, field):
    path = next(p for p in tree if p.startswith("mappings/"))
    doc = tree[path]
    if field == "schema_version":
        doc["nonportable_extensions"][0]["data"][field] = 2
    elif field == "ontology_ref":
        doc[field]["name"] = "missing"
    else:
        doc[field] = "0.2.0"
    failed, location, _ = next(native.validate_tree(tree, "warehouse"))
    assert failed == path and field in location
