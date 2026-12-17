"""Validate scenario members and reverse references at the native overlay boundary."""

import pytest
import yaml
from test_document_snapshots import kb as kb
from test_scenario_catalog import BASE, KB, PATH
from test_zone_c_git_commit import _seed_user_headers

ZONE = KB.removesuffix("/entities/scenarios")


def state(client):
    data = []
    for url in [ZONE + "/files", ZONE + "/commits", "/api/v1/builds/proj_kb/jobs"]:
        response = client.get(url)
        assert response.is_success, response.text
        data.append(response.json()["data"])
    return data


def test_closed_scenario_public_validation_is_read_only(kb):
    client, settings = kb
    original = state(client)
    body = dict(file_path=PATH, yaml_content=BASE)
    viewer = _seed_user_headers(settings, user_id="outside", username="outside", role_id="user")
    assert client.post(ZONE + "/validate", json=body, headers=viewer).status_code == 403
    assert client.post(ZONE + "/validate", json=body).json()["data"]["valid"]
    for key, value in [
        ("document_refs", [{"doc_id": "private"}]),
        ("concept_refs", ["concept:air__absent"]),
        ("overview_metrics", ["metric:air__unknown"]),
        ("metric_groups", []),
        ("ref", "invalid"),
        ("query", "SELECT 1"),
    ]:
        doc = yaml.safe_load(BASE)
        doc["annotations"]["semantica"]["scenarios"][0][key] = value
        result = client.post(
            ZONE + "/validate", json=dict(file_path=PATH, structured_doc=doc)
        ).json()["data"]
        assert (
            not result["valid"]
            and key in str(result["issues"])
            and "private" not in str(result["issues"])
        )
    assert state(client) == original


@pytest.mark.parametrize("missing", [True, False])
def test_joint_batch_resolves_only_stable_keys_in_the_same_overlay(kb, missing):
    client, _ = kb
    first = yaml.safe_load(BASE)
    second = yaml.safe_load(
        BASE.replace("air__", "hotel__")
        .replace("name: air", "name: hotel")
        .replace("channel__", "other__")
    )
    root = first["annotations"]["semantica"]
    del root["pending_metrics"]
    root["scenarios"][0].pop("overview_metrics")
    root["scenarios"][0]["metric_groups"][0]["metrics"] = [
        "metric:hotel__absent" if missing else "metric:hotel__net_sales_amt"
    ]
    files = [
        dict(operation="create", file_path=path, structured_doc=doc)
        for path, doc in [(PATH, first), ("ontology/hotel.ontology.yaml", second)]
    ]
    result = client.post(ZONE + "/validate-batch", json=dict(files=files)).json()["data"]
    assert result["valid"] is not missing, result
    if missing:
        assert (
            result["issues"][0]["file_path"] == PATH
            and "metric_groups" in result["issues"][0]["path"]
        )
