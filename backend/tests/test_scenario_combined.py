"""L13 — compare independent builds of one approved Git tree and physical snapshot."""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
import yaml
from fastapi.testclient import TestClient
from test_build_incremental import execute, submit
from test_build_sources import prepare_warehouse
from test_ossie_export import URL
from test_retrieval import search
from test_scenario_catalog import AIR, DW, PATH, SALES, read
from test_scenario_drafts import payload, zone
from test_scenario_review import decision, post
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs

from semantica_agent.app import create_app
from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.builds.views import read_for_search
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.jobs.usecases import run_claimed_job

SCENARIOS = DW.replace("proj_air", "proj_dw")
ZONE = zone(SCENARIOS)
REVIEW = "/api/v1/distillation/proj_dw"
JOBS = "/api/v1/builds/proj_dw/jobs"
DEBUG = "/api/v1/retrieval/proj_dw/debug-search"


def _view(client):
    state = client.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )
    return read_for_search(
        state.engine, state.settings, "proj_dw", actor.user.user_id, None, permission="ask:chat"
    )


def _commit(client, draft):
    item = REVIEW + "/items/" + draft["proposal_id"]
    post(client, item + "/decide", **decision(read(client, item)))
    result = post(client, ZONE + "/commits", proposal_id=draft["proposal_id"], revision=1)
    assert read(client, item)["delivery"]["state"] == "pending_dispatch"
    return item, result


def _full_reference(client, path):
    # Submitting full after incremental on the same DB would return the existing job.
    state = client.app.state
    with closing(sqlite3.connect(state.engine.url.database)) as source:
        with closing(sqlite3.connect(path)) as copy:
            source.backup(copy)
    settings = state.settings.model_copy(update={"database_url": f"sqlite:///{path}"})
    with TestClient(create_app(settings), headers=client.headers) as full:
        execute(full, submit(full, "full", JOBS))
        assert read(full, JOBS)["current"]["mode"] == "full"
        return _view(full), read(full, URL, preview=True), search(full, DEBUG, query="净销售额")


def _submit_scenarios(client, joint):
    changes = [dict(file_path=PATH, operation="update", yaml_content=AIR)]
    if joint:
        path = "semantic_models/air.semantic_model.yaml"
        doc = yaml.safe_load(_air_docs()[path])
        assert doc["datasets"][0]["metrics"][0]["nonportable_extensions"][0]["data"]["ref"] == SALES
        doc["datasets"][0]["metrics"][0]["display_name"] = "机票净销售额（含税）"
        changes.append(dict(file_path=path, operation="update", structured_doc=doc))
    draft = post(client, REVIEW + "/proposals", source="manual", title="经营场景", files=changes)
    return _commit(client, draft)


def _rollback_with_pending_change(client, old, live, item, original):
    source = AIR.replace("机票业务", "等待核对的新口径")
    pending = post(client, ZONE + "/drafts", **payload(client, SCENARIOS, "update", source))
    pending_item, next_commit = _commit(client, pending)
    path = JOBS.removesuffix("/jobs") + "/snapshots/" + old.release_id + "/rollback"
    preview = post(client, path, expected_release_id=live.release_id)
    assert preview["pending"]
    drain(client.app.state.engine, client.app.state.settings)
    assert _view(client) == old
    assert read(client, URL, preview=True) == original
    assert all(not issue["ref"].startswith("scenario:") for issue in original["issues"])
    assert read(client, SCENARIOS, commit_sha=old.manifest["c_commit"])["items"]["total"] == 0
    assert read(client, SCENARIOS)["commit_sha"] == next_commit["commit_sha"]
    assert not read(client, item)["delivery"]["effective"]
    paused = read(client, pending_item)["delivery"]
    assert paused["state"] == "needs_reconcile" and not paused["effective"]
    assert paused["current_release"] == old.release_id
    assert read(client, JOBS)["active_job_id"] is None


@pytest.mark.parametrize("joint", [True, False], ids=["with_metric", "scenario_only"])
def test_approved_scenario_incremental_matches_full_and_rollback_pauses_next(
    warehouse, tmp_path, joint
):
    client, _, _, root = warehouse
    batch = prepare_warehouse(warehouse)
    execute(client, submit(client, "full", JOBS))
    old = _view(client)
    original = read(client, URL, preview=True)
    assert "scenario" not in old.manifest["templates"]
    item, result = _submit_scenarios(client, joint)
    full, exported, recalled = _full_reference(client, tmp_path / "full.sqlite3")
    assert _view(client) == old
    state = client.app.state
    drain(state.engine, state.settings)
    job = result["build_job_id"]
    if joint:
        # Lose the delivered warehouse snapshot after dispatch and before execution.
        offline = root.rename(root.with_name("offline-b"))
        try:
            assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
        finally:
            offline.rename(root)
        assert _view(client) == old
        assert read(client, item)["delivery"]["state"] == "failed"
        assert read(client, URL, preview=True) == original
        job = submit(client, "incremental", JOBS)
    execute(client, job)
    live = _view(client)
    current = read(client, JOBS)["current"]
    assert current["mode"] == "incremental" and current["reused_chunks"] > 0
    assert live.release_id != full.release_id
    assert live.manifest == full.manifest
    assert live.vectors == full.vectors and live.vectors
    assert live.manifest["b_version"] == batch["batch_id"]
    assert live.manifest["c_commit"] == result["commit_sha"]
    assert read(client, item)["delivery"]["effective"]
    assert "scenario" not in live.manifest["templates"]
    assert "scenario:" in str(live.manifest["graph"] + live.manifest["chunks"])
    assert live.manifest["quarantine"] == old.manifest["quarantine"]
    # The metric title is the only allowed change to SQL-facing definitions.
    expected = deepcopy(old.manifest["evidence"])
    if joint:
        expected[SALES]["payload"]["display_name"] = "机票净销售额（含税）"
    for ref, previous in expected.items():
        actual = live.manifest["evidence"][ref]
        assert actual["sql_eligible"] == previous["sql_eligible"]
        if previous["sql_eligible"]:
            assert actual["payload"] == previous["payload"]
    assert read(client, URL, preview=True) == {**exported, "release_id": live.release_id}
    assert any(issue["ref"].startswith("scenario:") for issue in exported["issues"])
    hits = search(client, DEBUG, query="净销售额")["hits"]
    assert hits == recalled["hits"] and any(h["ref"] == SALES for h in hits)
    metric = next(h for h in hits if h["ref"] == SALES)
    assert metric["title"] == ("机票净销售额（含税）" if joint else "机票净销售额")
    assert metric["sql_eligible"]
    assert read(client, SCENARIOS, target_ref=SALES)["items"]["total"] == 2

    _rollback_with_pending_change(client, old, live, item, original)
