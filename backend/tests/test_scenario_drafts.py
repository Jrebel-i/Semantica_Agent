import yaml
from native_air import reviewed
from test_document_snapshots import kb as kb
from test_scenario_catalog import BASE, KB, PATH, SALES, read, scenes
from test_scenarios import state
from test_zone_c_git_commit import _seed_user_headers


def zone(url):
    return url.removesuffix("/entities/scenarios")


def payload(client, url, op="create", source=BASE):
    pin = read(client, url)
    if pin["commit_sha"] == "empty_tree":
        reviewed(client, url.split("/")[4], {PATH: scenes(count=0)})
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
    body = payload(client, KB)
    original = state(client)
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


def test_shared_metric_reorder_and_local_deletion(kb):
    client, settings = kb
    reviewed(client, "proj_kb", {PATH: scenes(count=2)})
    assert read(client, KB, target_ref=SALES)["items"]["total"] == 2
    target = zone(KB)
    body = payload(client, KB, "delete", None)
    viewer = _seed_user_headers(settings, user_id="reader", username="reader", role_id="user")
    assert client.post(target + "/drafts", json=body, headers=viewer).status_code == 403
    assert client.get(target + "/scenario-editor", headers=viewer).status_code == 403
    for key in ("base_commit", "a_snapshot_ref"):
        assert client.post(target + "/drafts", json=body | {key: "old"}).status_code == 409
    for bad in [
        dict(structured_doc={}),
        dict(yaml_content=BASE),
        dict(operation="update", yaml_content=BASE),
    ]:
        assert client.post(target + "/drafts", json=body | bad).status_code == 422
    saved = client.post(target + "/drafts", json=body)
    assert saved.status_code == 201, saved.text
    content = yaml.safe_load(saved.json()["data"]["yaml_content"])
    assert [s["ref"] for s in content["annotations"]["semantica"]["scenarios"]] == [
        "scenario:air__market"
    ]
    assert read(client, KB, target_ref=SALES)["items"]["total"] == 2
    assert client.post(target + "/drafts", json=body).status_code == 409
    assert client.patch("/api/v1/projects/proj_kb", json={"status": "archived"}).is_success
    assert client.post(target + "/drafts", json=body).status_code == 409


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
    file = dict(file_path=PATH, operation="update", yaml_content=raw)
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
