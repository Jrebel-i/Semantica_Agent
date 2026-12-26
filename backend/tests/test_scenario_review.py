"""S15.4 manual reviews use the same S06 commit path as other semantics."""

import pytest
import yaml
from native_air import air_docs, reviewed
from test_document_snapshots import kb as kb
from test_scenario_catalog import AIR, BASE, KB, PATH, SALES, read, scenes
from test_scenario_drafts import payload, zone
from test_zone_c_git_commit import _air_docs, _interrupt_commit, _manual_repo, _seed_user_headers

DW = KB.replace("proj_kb", "proj_air")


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
    reviewed(client, "proj_kb", {PATH: BASE})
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
    from test_native_adp import create_project

    create_project(client, "proj_air")
    reviewed(client, "proj_air", {PATH: BASE})
    repo = _manual_repo(settings)
    before = repo.read_tree(repo.get_head_sha())
    before = yaml.safe_load(before[PATH])
    before["annotations"]["semantica"]["scenarios"] = []
    saved = post(client, zone(DW) + "/drafts", **payload(client, DW, "delete", None))
    url = "/api/v1/distillation/proj_air/items/" + saved["proposal_id"]
    item = read(client, url)
    assert item["manifest_version"] == "v1"
    assert "scenario:air__adp" in item["files"][0]["diff_text"]
    post(client, url + "/decide", **decision(item))
    target = dict(proposal_id=saved["proposal_id"], revision=1)
    _interrupt_commit(client, settings, target)
    assert client.post(url + "/reopen", json=dict(expected_revision=1)).status_code == 409
    sha = repo.get_head_sha()
    restored = post(client, zone(DW) + "/commits/reconcile", **target)
    assert restored["recovered_from_git"] and restored["commit_sha"] == sha
    assert post(client, zone(DW) + "/commits", **target)["build_job_id"] == restored["build_job_id"]
    assert repo.get_head_sha() == sha and yaml.safe_load(repo.read_tree(sha)[PATH]) == before
    assert read(client, DW)["items"]["total"] == 0


def test_joint_target_removal_must_release_all_scenarios(kb):
    client, _ = kb
    reviewed(client, "proj_kb", {PATH: scenes(count=2)})
    doc = yaml.safe_load(scenes(count=2))
    root = doc["annotations"]["semantica"]
    del root["pending_metrics"]
    changes = [dict(file_path=PATH, operation="update", structured_doc=doc)]
    for remaining in (2, 1, 0):
        preview = post(client, zone(KB) + "/validate-batch", files=changes)
        assert preview["valid"] == (remaining == 0)
        if remaining:
            root["scenarios"].pop()
    reviewed(client, "proj_kb", {PATH: yaml.safe_dump(doc, allow_unicode=True)}, "update")
    assert read(client, KB)["items"]["total"] == 0 and SALES not in str(
        read(client, zone(KB) + "/files", path=PATH)["selected_file"]
    )


def test_only_file_create_then_remove_is_still_a_buildable_tree(kb):
    from test_build_incremental import execute, submit
    from test_build_sources import compile_project

    client, _ = kb
    reviewed(client, "proj_kb", {PATH: scenes(count=0)})
    execute(client, submit(client, "full"))
    for operation, source in [("create", BASE), ("delete", None)]:
        saved = post(client, zone(KB) + "/drafts", **payload(client, KB, operation, source))
        url = "/api/v1/distillation/proj_kb/items/" + saved["proposal_id"]
        post(client, url + "/decide", **decision(read(client, url)))
        result = post(client, zone(KB) + "/commits", proposal_id=saved["proposal_id"], revision=1)
        view = compile_project(client)
        assert view["c_commit"] == result["commit_sha"]
        assert "scenario" not in view["templates"]
        assert any(n["kind"] == "scenario" for n in view["graph"]) == (operation == "create")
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
            ref = SALES
            db.add(
                RuntimeDisable(
                    project_id="proj_kb",
                    ref=ref,
                    reasons='["blocked"]',
                    source_job_id=delivery["job_id"],
                )
            )
            db.flush()
            assert not revision_delivery(*args, b_version=None, affected=[ref]).effective
            assert revision_delivery(
                *args, b_version=None, affected=["metric:independent"]
            ).effective


def test_joint_patch_rechecks_the_preview_and_supersedes_single_approval(kb):
    client, settings = kb
    from test_native_adp import create_project

    create_project(client, "proj_air")
    reviewed(client, "proj_air", air_docs() | {PATH: AIR})
    target = zone(DW)
    source = AIR.replace("机票业务", "新描述")
    draft = post(client, target + "/drafts", **payload(client, DW, "update", source))
    proposal = draft["proposal_id"]
    item = "/api/v1/distillation/proj_air/items/" + proposal
    post(client, item + "/decide", **decision(read(client, item)))
    metric = "semantic_models/air.semantic_model.yaml"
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


@pytest.mark.parametrize(
    "change", ["title", "summary_note", "decision_rationale", "evidence", "files"]
)
def test_review_preserves_raw_scenario_source_until_file_edit(kb, change):
    client, _ = kb
    target = zone(KB)
    raw = "# 原文的注释和格式必须保留\n" + BASE
    saved = post(client, target + "/drafts", **payload(client, KB, source=raw))
    proposal = saved["proposal_id"]
    url = "/api/v1/distillation/proj_kb/items/" + proposal
    before = read(client, url + "/revisions/1")
    update = {change: "修改说明"}
    if change == "evidence":
        update = dict(
            summary_note="复核",
            decision_rationale="核对口径",
            conflicts=[],
            pending_items=[],
            clarifications={},
        )
    if change == "files":
        replacement = BASE.replace("机票业务", "修订后的场景")
        update = dict(files=[dict(file_path=PATH, operation="update", yaml_content=replacement)])
    edited = client.patch(url + "/draft", json={"expected_revision": 1, **update})
    assert edited.is_success, edited.text
    after = edited.json()["data"]
    restored = read(client, target + "/scenario-editor", proposal_id=proposal)
    (latest,) = read(client, target + "/files")["drafts"]
    assert after["current_revision"] == restored["revision"] == latest["revision"] == 2
    assert read(client, url + "/revisions/1") == before
    (file,) = after["files"]
    if change == "files":
        assert "修订后的场景" in file["yaml_content"]
        assert before["manifest_sha256"] != after["manifest_sha256"]
        expected = file
    else:
        assert "# 原文" not in file["yaml_content"]
        assert before["manifest_sha256"] == after["manifest_sha256"]
        expected = saved
    assert restored["yaml_content"] == expected["yaml_content"]
    for key in ("yaml_content", "content_sha256", "diff_text"):
        assert latest[key] == expected[key]
