"""S15.3 scenarios through S06 drafts and immutable S11 manual revisions."""

import yaml
from test_document_snapshots import kb as kb
from test_scenario_catalog import (
    AIR,
    BASE,
    DW,
    KB,
    PATH,
    RATIO,
    SALES,
    read,
    seed_reading,
    warehouse,
)
from test_scenarios import state
from test_zone_c_git_commit import _seed_user_headers


def zone(url):
    return url.removesuffix("/entities/scenarios")


def payload(client, url, op="create", source=BASE):
    pin = read(client, url)
    return dict(
        file_path=PATH,
        operation=op,
        scenario_ref="scenario:air__adp",
        base_commit=pin["commit_sha"],
        a_snapshot_ref=pin["a_snapshot_ref"],
        expected_revision=0,
        yaml_content=source,
    )


def test_resume_manual_scenario_and_detect_another_edit(kb):
    client, settings = kb
    target = zone(KB)
    original = state(client)
    body = payload(client, KB)
    first = client.post(target + "/drafts", json=body)
    assert first.status_code == 201, first.text
    saved = first.json()["data"]
    assert saved["revision"] == 1
    proposal = saved["proposal_id"]
    assert client.post(target + "/drafts", json=body).status_code == 409
    another = _seed_user_headers(settings, user_id="reviewer", username="editor", role_id="admin")
    edit = body | dict(
        proposal_id=proposal, expected_revision=1, yaml_content=BASE.replace("机票业务", "新描述")
    )
    second = client.post(target + "/drafts", json=edit, headers=another)
    assert second.status_code == 201 and second.json()["data"]["revision"] == 2, second.text
    conflict = client.post(target + "/drafts", json=edit | dict(yaml_content=BASE))
    assert conflict.status_code == 409 and "新描述" in conflict.text
    loaded = read(client, target + "/scenario-editor", proposal_id=proposal)
    assert loaded["revision"] == 2 and "新描述" in loaded["yaml_content"]
    old = read(client, "/api/v1/distillation/proj_kb/items/" + proposal + "/revisions/1")
    assert "机票业务" in str(old) and "新描述" not in str(old)
    assert state(client)[1:] == original[1:]
    assert read(client, KB)["items"]["total"] == 0


def test_shared_gmv_reorder_remove_reference_and_delete_only_selected_scene(kb):
    from test_scenario_catalog import commit
    from test_zone_c_git_commit import _air_docs

    client, settings = kb
    warehouse(client, settings)
    gmv = "metric:air__gmv"
    metric_path = "semantic/air.yaml"
    metrics = yaml.safe_load(_air_docs()[metric_path])
    metrics["metrics"].append(metrics["metrics"][0] | dict(ref=gmv, display_name="GMV"))
    commit(client, settings, "proj_air", metric_path, yaml.safe_dump(metrics, allow_unicode=True))
    shared = AIR.replace(SALES, gmv)
    commit(client, settings, "proj_air", PATH, shared)
    target = zone(DW)
    original = read(client, target + "/files", path=metric_path)["selected_file"]
    assert read(client, DW, target_ref=gmv)["items"]["total"] == 2
    manifest = yaml.safe_load(shared)
    adp, other = manifest["scenarios"]
    adp["metric_groups"].pop()
    adp["overview_metrics"].reverse()
    body = payload(client, DW, "update", None) | dict(structured_doc=manifest)
    response = client.post(target + "/drafts", json=body)
    assert response.status_code == 201, response.text
    saved = response.json()["data"]
    assert yaml.safe_load(saved["yaml_content"])["scenarios"][0]["overview_metrics"] == [RATIO, gmv]
    rev = body | dict(proposal_id=saved["proposal_id"], expected_revision=1)
    adp["metric_groups"][0]["metrics"].remove(gmv)
    refused = client.post(target + "/drafts", json=rev)
    assert refused.status_code == 422 and "overview_metrics[1]" in refused.text
    other["display_name"] = "不可覆盖"
    adp["overview_metrics"].remove(gmv)
    assert client.post(target + "/drafts", json=rev).status_code == 422
    deleted = client.post(
        target + "/drafts", json=rev | dict(operation="delete", structured_doc=None)
    )
    assert deleted.status_code == 201, deleted.text
    assert (
        yaml.safe_load(deleted.json()["data"]["yaml_content"])["scenarios"]
        == yaml.safe_load(shared)["scenarios"][1:]
    )
    assert original == read(client, target + "/files", path=metric_path)["selected_file"]
    assert read(client, DW, target_ref=gmv)["items"]["total"] == 2


def test_document_choices_stale_source_permissions_and_last_scene_deletion(kb):
    from test_document_snapshots import publish_version

    client, settings = kb
    task = seed_reading(client, settings)
    target = zone(KB)
    editor = read(client, target + "/scenario-editor", scenario_ref="scenario:air__adp")
    assert any(
        c["ref"] == task["doc_id"] and c["version"] == task["version_id"] for c in editor["choices"]
    )
    assert any(c["ref"] == "concept:air__carrier_code" for c in editor["choices"])
    body = payload(client, KB, "update", editor["yaml_content"])
    viewer = _seed_user_headers(settings, user_id="readonly", username="reader", role_id="user")
    assert client.post(target + "/drafts", json=body, headers=viewer).status_code == 403
    assert client.get(target + "/scenario-editor", headers=viewer).status_code == 403
    assert client.post(target + "/drafts", json=body | dict(base_commit="old")).status_code == 409
    assert (
        client.post(
            target + "/drafts",
            json=body
            | dict(yaml_content=body["yaml_content"].replace(task["doc_id"], "other_project")),
        ).status_code
        == 422
    )
    assert (
        client.post(
            target + "/drafts", json=body | dict(structured_doc={"layer": "scenario"})
        ).status_code
        == 422
    )
    success = client.post(target + "/drafts", json=body)
    assert success.status_code == 201, success.text
    publish_version(client, settings, "新版")
    assert read(
        client, target + "/scenario-editor", proposal_id=success.json()["data"]["proposal_id"]
    )["stale"]
    assert client.post(target + "/drafts", json=body).status_code == 409
    deletion = payload(client, KB, "delete", None)
    response = client.post(target + "/drafts", json=deletion)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["operation"] == "delete"
    assert read(client, KB)["items"]["total"] == 1
    assert client.patch("/api/v1/projects/proj_kb", json={"status": "archived"}).is_success
    assert (
        client.post(target + "/drafts", json=deletion).json()["code"]
        == "PROJECT_ARCHIVED_READ_ONLY"
    )


def test_resume_original_yaml_while_manual_review_signs_canonical_content(kb):
    import hashlib

    client, _ = kb
    target = zone(KB)
    raw = "# 按原文恢复\n" + BASE
    response = client.post(target + "/drafts", json=payload(client, KB, source=raw))
    assert response.status_code == 201, response.text
    saved = response.json()["data"]
    proposal = saved["proposal_id"]
    assert read(client, target + "/scenario-editor", proposal_id=proposal)["yaml_content"] == raw
    assert saved["content_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    file = dict(file_path=PATH, operation="create", yaml_content=raw)
    validation = client.post(target + "/validate-batch", json={"files": [file]}).json()["data"]
    assert validation["valid"]
    revision = read(client, "/api/v1/distillation/proj_kb/items/" + proposal + "/revisions/1")
    reviewed = revision["files"][0]
    assert revision["manifest_sha256"] == validation["manifest_sha256"]
    assert (
        reviewed["content_sha256"] == hashlib.sha256(reviewed["yaml_content"].encode()).hexdigest()
    )
    assert yaml.safe_load(reviewed["yaml_content"]) == yaml.safe_load(raw)
    assert "# 按原文恢复" not in reviewed["diff_text"]
