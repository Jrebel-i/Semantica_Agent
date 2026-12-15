"""S15.4 manual reviews use the same S06 commit path as other semantics."""

import yaml
from test_document_snapshots import kb as kb
from test_scenario_catalog import (
    AIR,
    BASE,
    DW,
    KB,
    PATH,
    SALES,
    commit,
    read,
    seed_reading,
    warehouse,
)
from test_scenario_drafts import payload, zone
from test_zone_c_git_commit import _air_docs, _interrupt_commit, _manual_repo, _seed_user_headers


def post(client, url, **data):
    response = client.post(url, json=data)
    assert response.is_success, response.text
    return response.json()["data"]


def decision(item):
    return dict(
        action="approve",
        expected_revision=item["current_revision"],
        expected_manifest_sha256=item["manifest_sha256"],
    )


def test_scenario_review_keeps_decisions_and_uses_document_snapshot(kb):
    client, settings = kb
    seed_reading(client, settings)
    original = read(client, zone(KB) + "/files", path=PATH)["selected_file"]["yaml_content"]
    saved = post(
        client,
        zone(KB) + "/drafts",
        **payload(client, KB, "update", original.replace("机票业务", "新描述")),
    )
    url = "/api/v1/distillation/proj_kb/items/" + saved["proposal_id"]
    first = read(client, url)
    viewer = _seed_user_headers(settings, user_id="reader", username="reader", role_id="user")
    assert client.post(url + "/decide", json=decision(first), headers=viewer).status_code == 403
    post(client, url + "/decide", action="reject", expected_revision=1, comment="请补充")
    second = post(client, url + "/reopen", expected_revision=1)
    assert client.post(url + "/decide", json=decision(first)).status_code == 409
    approved = post(client, url + "/decide", **decision(second))
    assert [d["action"] for d in approved["decisions"]] == ["reject", "reopen", "approve"]
    post(client, zone(KB) + "/commits", proposal_id=saved["proposal_id"], revision=2)
    assert "新描述" in str(read(client, KB))


def test_last_scenario_deleted_once_after_interruption(kb):
    client, settings = kb
    warehouse(client, settings)
    commit(client, settings, "proj_air", PATH, BASE)
    repo = _manual_repo(settings)
    before = repo.read_tree(repo.get_head_sha())
    before.pop(PATH)
    saved = post(client, zone(DW) + "/drafts", **payload(client, DW, "delete", None))
    url = "/api/v1/distillation/proj_air/items/" + saved["proposal_id"]
    item = read(client, url)
    assert item["manifest_version"] == "v2"
    assert "-layer: scenario" in item["files"][0]["diff_text"]
    post(client, url + "/decide", **decision(item))
    target = dict(proposal_id=saved["proposal_id"], revision=1)
    _interrupt_commit(client, settings, target)
    assert client.post(url + "/reopen", json=dict(expected_revision=1)).status_code == 409
    sha = repo.get_head_sha()
    restored = post(client, zone(DW) + "/commits/reconcile", **target)
    assert restored["recovered_from_git"] and restored["commit_sha"] == sha
    assert post(client, zone(DW) + "/commits", **target)["build_job_id"] == restored["build_job_id"]
    assert repo.get_head_sha() == sha and repo.read_tree(sha) == before
    assert read(client, DW)["items"]["total"] == 0


def test_joint_target_removal_must_release_all_scenarios(kb):
    client, settings = kb
    warehouse(client, settings)
    path = "semantic/air.yaml"
    doc = yaml.safe_load(_air_docs()[path])
    doc["metrics"] = [m for m in doc["metrics"] if m["ref"] != SALES]
    change = dict(file_path=path, operation="update", structured_doc=doc)
    preview = post(client, zone(DW) + "/validate-batch", files=[change])
    assert not preview["valid"]
    assert {"scenario:air__adp", "scenario:air__market"} <= set(
        preview["impact_summary"]["affected_entities"]
    )
    changes = [change, dict(file_path=PATH, operation="delete")]
    item = post(
        client,
        "/api/v1/distillation/proj_air/proposals",
        source="manual",
        title="撤销",
        files=changes,
    )
    post(
        client,
        "/api/v1/distillation/proj_air/items/" + item["proposal_id"] + "/decide",
        **decision(item),
    )
    result = post(client, zone(DW) + "/commits", proposal_id=item["proposal_id"], revision=1)
    tree = _manual_repo(settings).read_tree(result["commit_sha"])
    assert PATH not in tree and SALES not in tree[path]


def test_only_file_create_then_remove_is_still_a_buildable_tree(kb):
    from test_build_incremental import execute, submit
    from test_build_sources import compile_project

    client, _ = kb
    execute(client, submit(client, "full"))
    for operation, source in [("create", BASE), ("delete", None)]:
        saved = post(client, zone(KB) + "/drafts", **payload(client, KB, operation, source))
        url = "/api/v1/distillation/proj_kb/items/" + saved["proposal_id"]
        post(client, url + "/decide", **decision(read(client, url)))
        result = post(client, zone(KB) + "/commits", proposal_id=saved["proposal_id"], revision=1)
        view = compile_project(client)
        assert view["c_commit"] == result["commit_sha"]
        assert ("scenario" in view["templates"]) == (operation == "create")
        assert "scenario:" not in str(view["graph"] + view["chunks"])
        assert not read(client, url)["delivery"]["effective"]
        execute(client, submit(client))
        after = read(client, url)
        delivery = after["delivery"]
        assert delivery["current_commit"] == result["commit_sha"] and delivery["effective"]

        from sqlalchemy.orm import Session

        from semantica_agent.modules.builds.delivery import revision_delivery
        from semantica_agent.modules.builds.models import RuntimeDisable

        with Session(client.app.state.engine) as db:
            args = (db, "proj_kb", after["build_job_id"], result["commit_sha"])
            assert not revision_delivery(*args, b_version="unrelated", affected=[]).effective
            ref = "metric:blocked"
            db.add(
                RuntimeDisable(
                    project_id="proj_kb", ref=ref, reasons="[]", source_job_id=delivery["job_id"]
                )
            )
            db.flush()
            assert not revision_delivery(*args, b_version=None, affected=[ref]).effective
            assert revision_delivery(
                *args, b_version=None, affected=["metric:independent"]
            ).effective


def test_joint_patch_rechecks_the_preview_and_supersedes_single_approval(kb):
    client, settings = kb
    warehouse(client, settings)
    target = zone(DW)
    source = AIR.replace("机票业务", "新描述")
    draft = post(client, target + "/drafts", **payload(client, DW, "update", source))
    proposal = draft["proposal_id"]
    item = "/api/v1/distillation/proj_air/items/" + proposal
    post(client, item + "/decide", **decision(read(client, item)))
    metric = "semantic/air.yaml"
    body = dict(
        expected_revision=1,
        files=[
            dict(file_path=PATH, operation="update", yaml_content=source),
            dict(file_path=metric, operation="update", yaml_content=_air_docs()[metric]),
        ],
    )
    preview = post(client, target + "/validate-batch", files=body["files"])
    assert (
        client.patch(
            item + "/draft", json=body | dict(preview_manifest_sha256="0" * 64)
        ).status_code
        == 409
    )
    updated = client.patch(
        item + "/draft", json=body | dict(preview_manifest_sha256=preview["manifest_sha256"])
    )
    assert updated.is_success, updated.text
    assert updated.json()["data"]["current_revision"] == 2
    assert (
        client.post(target + "/commits", json=dict(proposal_id=proposal, revision=1)).status_code
        == 409
    )
    post(client, item + "/decide", **decision(read(client, item)))
    post(client, target + "/commits", proposal_id=proposal, revision=2)
    assert "新描述" in str(read(client, DW))
