"""S15.1 ADP manifest contracts and read-only validation."""

from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version, stage
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline
from semantica_agent.modules.semantics.validator import validate_zone_c_document

C_ZONE = Path(__file__).resolve().parents[2] / "init" / "c_zone"
ADP = """layer: scenario
template_version: 1
scenarios:
  - ref: scenario:air__adp
    display_name: 机票 ADP
    description: 机票 ADP 业务的经营分析与效果评估
    ai_context:
      synonyms: [ADP, 机票ADP]
      examples: [昨天机票 ADP 经营情况怎么样？]
    document_refs:
      - doc_id: air_adp_guide
    concept_refs: [concept:air__adp_order, concept:air__valid_order]
    metric_groups:
      - name: 经营规模
        metrics: [metric:air__adp_order_cnt, metric:air__adp_gmv]
      - name: 盈利能力
        metrics: [metric:air__adp_profit, metric:air__adp_profit_rate]
    overview_metrics: [metric:air__adp_order_cnt, metric:air__adp_gmv, metric:air__adp_profit]
"""
PATH = "scenarios/air/adp.yaml"


@pytest.mark.parametrize(
    "schema",
    [
        yaml.safe_load((C_ZONE / "templates/assets.schema.yaml").read_text()),
        yaml.safe_load(
            (
                Path(__file__).parents[1]
                / "src/semantica_agent/modules/semantics/assets.schema.yaml"
            ).read_text()
        ),
    ],
    ids=["design", "archived"],
)
def test_adp_closed_schema_and_original_layers(schema):
    validator = Draft202012Validator(schema)
    for path in ["ontology/air.yaml", "mappings/air.mapping.yaml", "semantic/air.yaml"]:
        validator.validate(yaml.safe_load((C_ZONE / path).read_text()))
    validator.validate(yaml.safe_load(ADP))
    for before, after in [
        ("template_version: 1", "template_version: 2"),
        ("scenario:air__adp", "metric:air__adp"),
        ("display_name: 机票 ADP", "display_name: ' '"),
        ("doc_id: air_adp_guide", "doc_id: 1"),
        ("concept:air__adp_order", "metric:air__adp_order"),
        ("metric:air__adp_order_cnt", "metric:air__adp_gmv"),
        ("name: 盈利能力", "name: 盈利能力\n        formula: example"),
    ]:
        assert not validator.is_valid(yaml.safe_load(ADP.replace(before, after)))


def test_scenario_reports_the_offending_field_without_exposing_targets():
    for before, after, field in [
        ("metric:air__adp_order_cnt", "metric:air__adp_gmv", "metric_groups[0].metrics[1]"),
        ("metric:air__adp_profit_rate", "concept:air__private", "metric_groups[1].metrics[1]"),
        ("metric:air__adp_profit_rate", "metric:air__private", "metric_groups[1].metrics[1]"),
        ("name: 盈利能力", "name: 盈利能力\n        formula: private", "metric_groups[1].formula"),
        ("display_name: 机票 ADP", "", "display_name"),
        ("concept:air__adp_order", "concept:air__valid_order", "concept_refs[1]"),
        (
            "- doc_id: air_adp_guide",
            "- doc_id: air_adp_guide\n      - doc_id: air_adp_guide",
            "document_refs[1].doc_id",
        ),
        (
            "overview_metrics: [metric:air__adp_order_cnt",
            "overview_metrics: [metric:air__adp_profit",
            "overview_metrics[2]",
        ),
        (
            "overview_metrics: [metric:air__adp_order_cnt",
            "overview_metrics: [metric:air__private",
            "overview_metrics[0]",
        ),
    ]:
        outcome = validate_zone_c_document(
            file_path=PATH, yaml_content=ADP.replace(before, after, 1)
        )
        assert not outcome.valid
        assert f"scenarios[0].{field}" in [i.path for i in outcome.issues]
        assert "private" not in str(outcome.issues)

    for path in ["overrides/adp.yaml", "templates/adp.yaml", "ontology/adp.yaml"]:
        assert not validate_zone_c_document(file_path=path, yaml_content=ADP).valid
    for suffix, code in [
        ("\n---\n{}", "SEMANTIC_MULTI_DOC_NOT_ALLOWED"),
        ("    description: duplicate", "SEMANTIC_DUPLICATE_KEY"),
    ]:
        result = validate_zone_c_document(file_path=PATH, yaml_content=ADP + suffix)
        assert result.issues[0].code == code


ZONE = "/api/v1/knowledge/proj_kb/zone-c"


def state(client):
    data = []
    for url in [ZONE + "/files", ZONE + "/commits", "/api/v1/builds/proj_kb/jobs"]:
        response = client.get(url)
        assert response.status_code == 200, response.text
        data.append(response.json()["data"])
    return data


def test_validation_resolves_only_visible_confirmed_versions_and_never_writes(kb):
    client, settings = kb
    task = publish_version(client, settings)
    snapshot = client.get("/api/v1/knowledge/proj_kb/zone-a/snapshots").json()["data"][
        "snapshot_ref"
    ]
    commit_zone_c_file_baseline(
        client.app.state.engine,
        "proj_kb",
        file_path="ontology/air.yaml",
        yaml_content=(C_ZONE / "ontology/air.yaml").read_text(),
        actor_user_id="maintainer",
    )
    manifest = yaml.safe_load(ADP)
    entry = manifest["scenarios"][0]
    del entry["metric_groups"], entry["overview_metrics"]
    entry["concept_refs"] = ["concept:air__carrier_code"]
    entry["document_refs"] = [{"doc_id": task["doc_id"]}]
    body = dict(file_path=PATH, structured_doc=manifest)
    viewer = _seed_user_headers(settings, user_id="usr_viewer", username="viewer", role_id="user")
    assert client.post(ZONE + "/validate", json=body, headers=viewer).status_code == 403
    assert (
        client.post(
            "/api/v1/projects",
            json=dict(id="proj_other", name="乙", type="knowledge_only", initial_members=[]),
        ).status_code
        == 201
    )
    other = publish_version(client, settings, project_id="proj_other")
    stage(client, "待确认的新版")
    before = state(client)
    response = client.post(ZONE + "/validate", json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["valid"] and data["document_versions"] == {task["doc_id"]: task["version_id"]}
    assert data["a_snapshot_ref"] == snapshot
    stale = client.post(ZONE + "/validate", json=dict(body, a_snapshot_ref="a_snap_empty"))
    assert not stale.json()["data"]["valid"]
    entry["document_refs"][0]["doc_id"] = other["doc_id"]
    invalid = client.post(ZONE + "/validate", json=body).json()["data"]
    assert not invalid["valid"]
    assert invalid["issues"][0]["path"] == "scenarios[0].document_refs[0].doc_id"
    assert other["version_id"] not in str(invalid) and not invalid["document_versions"]
    entry["document_refs"][0]["doc_id"] = "missing"
    assert client.post(ZONE + "/validate", json=body).json()["data"]["issues"] == invalid["issues"]
    entry.pop("document_refs")
    draft = client.post(ZONE + "/drafts", json=dict(body, operation="create"))
    assert draft.status_code == 422, draft.text
    assert state(client) == before


def test_joint_batch_resolves_only_stable_keys_in_the_same_overlay(kb):
    client, settings = kb
    assert (
        client.post(
            "/api/v1/projects",
            json=dict(id="proj_air", name="机票", type="warehouse", initial_members=[]),
        ).status_code
        == 201
    )
    task = publish_version(client, settings, project_id="proj_air")
    url = "/api/v1/knowledge/proj_air/zone-c/validate-batch"
    peers = [
        dict(file_path=path, operation="create", yaml_content=(C_ZONE / path).read_text())
        for path in ["ontology/air.yaml", "mappings/air.mapping.yaml", "semantic/air.yaml"]
    ]
    manifest = yaml.safe_load(ADP)
    entry = manifest["scenarios"][0]
    entry.update(
        document_refs=[dict(doc_id=task["doc_id"])],
        concept_refs=["concept:air__carrier_code"],
        metric_groups=[
            dict(name=name, metrics=["metric:air__net_sales_amt"])
            for name in ["经营规模", "盈利能力"]
        ],
        overview_metrics=["metric:air__net_sales_amt"],
    )
    scenario = dict(file_path=PATH, operation="create", structured_doc=manifest)

    def validate(*files):
        response = client.post(url, json=dict(files=files))
        assert response.status_code == 200, response.text
        return response.json()["data"]

    result = validate(scenario, *peers)
    assert result["valid"], result["issues"]
    assert result["document_versions"] == {task["doc_id"]: task["version_id"]}
    forged = client.post(
        url,
        json=dict(
            files=[scenario],
            baseline_files=[
                dict(file_path=p["file_path"], yaml_content=p["yaml_content"]) for p in peers
            ],
        ),
    )
    assert not forged.json()["data"]["valid"]
    duplicate = validate(scenario, dict(scenario, file_path="scenarios/other.yaml"), *peers)
    assert not duplicate["valid"]
    assert duplicate["issues"][0]["path"] == "scenarios[0].ref"
    entry["metric_groups"][1]["metrics"][0] = "metric:air__not_here"
    peers[2]["yaml_content"] = peers[2]["yaml_content"].replace(
        "机票净销售额", "metric:air__not_here"
    )
    invalid = validate(scenario, *peers)
    assert not invalid["valid"]
    assert invalid["issues"][0]["path"] == "scenarios[0].metric_groups[1].metrics[0]"


def test_batch_resolves_all_scenario_documents_once_and_locates_missing_refs():
    from semantica_agent.modules.semantics.batch_validator import (
        BaselineFileRecord,
        BatchFileChangeInput,
        validate_zone_c_batch_overlay,
    )

    def scenario(name, *ids):
        entry = dict(
            ref=f"scenario:air__{name}",
            display_name=name,
            description="订单口径",
            document_refs=[dict(doc_id=doc_id) for doc_id in ids],
        )
        return dict(layer="scenario", template_version=1, scenarios=[entry])

    current = scenario("overview", "shared", "absent")
    path = "scenarios/air/overview.yaml"
    baseline = BaselineFileRecord(path, yaml.safe_dump(current), "base", current)
    calls = []

    def resolve(ids):
        calls.append(ids.copy())
        return {"shared": "v1", "guide": "v2"}

    result = validate_zone_c_batch_overlay(
        baseline_files={path: baseline},
        project_type="knowledge_only",
        changes=[
            BatchFileChangeInput(
                PATH, "create", structured_doc=scenario("adp", "guide", "shared", "missing")
            )
        ],
        resolve_documents=resolve,
    )
    assert calls == [{"shared", "guide", "missing", "absent"}]
    assert not result.valid
    assert {
        (issue.file_path, issue.path, issue.unedited_downstream) for issue in result.issues
    } == {
        (PATH, "scenarios[0].document_refs[2].doc_id", False),
        (path, "scenarios[0].document_refs[1].doc_id", True),
    }
