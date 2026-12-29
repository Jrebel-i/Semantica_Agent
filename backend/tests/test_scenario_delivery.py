"""S15.4 published outputs and rollback use the approved management manifest."""

import pytest
from test_build_incremental import execute, submit
from test_build_sources import compile_project, prepare_warehouse
from test_document_snapshots import kb as kb
from test_ossie_export import URL
from test_scenario_catalog import AIR, DW, PATH, read
from test_scenario_drafts import zone
from test_scenario_review import decision, post
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs


def test_joint_revision_publishes_without_extra_search_or_sql_and_rolls_back(warehouse):
    from semantica_agent.modules.builds.events import drain

    client, *_ = warehouse
    prepare_warehouse(warehouse)
    jobs = "/api/v1/builds/proj_dw/jobs"
    execute(client, submit(client, "full", jobs))
    old = read(client, jobs)["current"]
    prior = compile_project(client, "proj_dw")
    target = zone(DW).replace("proj_air", "proj_dw")
    changes = [dict(file_path=PATH, operation="update", yaml_content=AIR)]
    metric = "semantic_models/air.semantic_model.yaml"
    import yaml

    doc = yaml.safe_load(_air_docs()[metric])
    doc["datasets"][0]["metrics"][0]["display_name"] = "净销售额（含税）"
    changes.append(dict(file_path=metric, operation="update", structured_doc=doc))
    preview = post(client, target + "/validate-batch", files=changes)
    assert len(preview["files_summary"]) == 2 and all(
        f["diff_text"] for f in preview["files_summary"]
    )
    url = "/api/v1/distillation/proj_dw"
    proposal = post(client, url + "/proposals", source="manual", title="联合调整", files=changes)
    item = url + "/items/" + proposal["proposal_id"]
    post(client, item + "/decide", **decision(proposal))
    res = post(client, target + "/commits", proposal_id=proposal["proposal_id"], revision=1)
    ready = read(client, item)["delivery"]
    assert ready["current_release"] == old["release_id"] and ready["state"] == "pending_dispatch"
    assert not ready["effective"] and ready["published_release"] is None
    drain(client.app.state.engine, client.app.state.settings)
    execute(client, res["build_job_id"])
    live = read(client, item)["delivery"]
    assert live["current_commit"] == res["commit_sha"] and live["stage"] == "published"
    assert live["effective"] and live["published_release"] == live["current_release"]
    assert live["waiting_reason"] is None
    manifest = compile_project(client, "proj_dw")
    assert manifest["build_contract_version"] == "s18.0" and "grain_proofs" not in manifest
    assert "scenario:" in str(manifest["graph"] + manifest["chunks"])
    assert {r for r, v in manifest["evidence"].items() if v["sql_eligible"]} == {
        r for r, v in prior["evidence"].items() if v["sql_eligible"]
    }
    assert "场景扩展" in str(read(client, URL, preview=True))
    post(
        client,
        jobs.removesuffix("/jobs") + "/snapshots/" + old["release_id"] + "/rollback",
        expected_release_id=live["current_release"],
    )
    assert "场景扩展" not in str(read(client, URL, preview=True))
    rolled_back = read(client, item)["delivery"]
    assert rolled_back["current_commit"] == old["c_commit"]
    assert not rolled_back["effective"] and rolled_back["waiting_reason"] == "release_rolled_back"
    assert rolled_back["published_release"] == live["published_release"]


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("merged", [False, True], ids=["direct", "legacy-merge"])
def test_coalesced_scenario_follows_retry_on_actual_build_commit(kb, monkeypatch, failures, merged):
    from test_build_incremental import URL as jobs
    from test_scenario_catalog import BASE, KB
    from test_scenario_drafts import payload

    from semantica_agent.modules.builds import worker
    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, settings = kb
    engine = client.app.state.engine
    payload(client, KB)
    execute(client, submit(client, "full"))

    def commit(operation, source):
        draft = post(client, zone(KB) + "/drafts", **payload(client, KB, operation, source))
        item = "/api/v1/distillation/proj_kb/items/" + draft["proposal_id"]
        post(client, item + "/decide", **decision(read(client, item)))
        result = post(client, zone(KB) + "/commits", proposal_id=draft["proposal_id"], revision=1)
        return item, result

    item, first = commit("create", BASE)
    second_item, second = commit("update", BASE.replace("机票业务", "新描述"))
    drain(engine, settings)
    assert not read(client, item)["delivery"]["effective"]
    assert read(client, second_item)["delivery"]["job_id"] == second["build_job_id"]
    if merged:
        # #75 historically queued the earlier event against a later Git head.
        # Today's dispatcher skips superseded commits. Recreate only that persisted link.
        import json

        from sqlalchemy.orm import Session

        from semantica_agent.modules.jobs.models import BackgroundJob

        with Session(engine) as db, db.begin():
            event = db.get(BackgroundJob, first["build_job_id"])
            event.state = "queued"
            event.result_json = json.dumps({"merged_into": second["build_job_id"]})
    else:
        item = second_item
    initial = read(client, jobs)["current"]

    def delivery(job_id, state):
        history = read(client, jobs)
        latest = next(job for job in history["items"] if job["job_id"] == job_id)
        result = read(client, item)["delivery"]
        assert result["job_id"] == job_id and result["state"] == latest["status"] == state
        assert result["build_commit"] == latest["c_commit"] == second["commit_sha"]
        assert result["failure"] == latest["failure"]
        assert result["effective"] == (state == "succeeded")
        current = history["current"]
        assert result["current_commit"] == current["c_commit"]
        assert result["current_release"] == current["release_id"]
        if state != "succeeded":
            assert current == initial
        return result

    def fail(*args):
        raise ValueError("test failure")

    retry = second["build_job_id"]
    for _ in range(failures):
        delivery(retry, "pending_dispatch")
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_publish", fail)
            assert run_claimed_job(engine, retry, settings=settings) == "failed"
        failed = delivery(retry, "failed")
        assert failed["state"] == "failed" and failed["failure"]
        assert failed["current_commit"] != first["commit_sha"]
        retry = submit(client)
        assert retry != failed["job_id"]
    delivery(retry, "pending_dispatch")
    execute(client, retry)
    live = delivery(retry, "succeeded")
    assert live["current_commit"] == second["commit_sha"]
    assert live["job_id"] == retry and live["state"] == "succeeded" and not live["failure"]
