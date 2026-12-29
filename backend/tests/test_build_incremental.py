"""S07.2 incremental publication, automatic outbox and failure boundaries."""

from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.jobs.usecases import run_claimed_job

URL = "/api/v1/builds/proj_kb/jobs"


def submit(client, mode="incremental", url=URL):
    res = client.post(url, json={"mode": mode, "trigger_reason": "更新"})
    assert res.status_code == 200, res.text
    return res.json()["data"]["job_id"]


def execute(client, job):
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"


def test_incremental_add_retains_old_chunks_and_reuses_same_full_result(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = client.get(URL).json()["data"]["current"]
    confirm(client, settings, stage(client, "新增", filename="hotel.md"))
    job = submit(client)
    execute(client, job)
    page = client.get(URL, params={"job_id": job}).json()["data"]
    assert page["current"]["mode"] == "incremental"
    assert page["current"]["chunk_total"] > old["chunk_total"] > 0
    assert page["current"]["reused_chunks"] == old["chunk_total"]
    assert page["report"]["base_release_id"] == old["release_id"]
    assert page["report"]["documents"] and page["report"]["gate"] == "published"
    assert submit(client, "full") == job


def test_authenticated_delivery_events_coalesce_behind_active_job(warehouse):
    import json

    from sqlalchemy import select
    from test_zone_b_publication import BASE, pull

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
    from semantica_agent.modules.warehouse.snapshot_store import publish

    client, gateway, factory, root = warehouse
    state = client.app.state
    url = URL.replace("proj_kb", "proj_dw")

    def deliver():
        batch = pull(client)["batch_id"]
        with factory() as s:
            row = s.get(DtbPullBatch, batch)
            publish(
                root,
                json.loads(row.manifest_json),
                list(
                    s.scalars(
                        select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == batch)
                    )
                ),
            )
        res = client.post(BASE + "/batches/" + batch + "/confirm-import")
        assert res.is_success, res.text
        return res.json()["data"]

    def scan():
        from semantica_agent.db.engine import create_db_engine

        engine = create_db_engine(state.settings.database_url)
        try:
            drain(engine, state.settings)
        finally:
            engine.dispose()
        return client.get(url).json()["data"]

    deliver()
    assert scan()["total"] == 0
    execute(client, submit(client, "full", url))
    assert scan()["total"] == 1
    gateway.tables_rows[0]["table_comment"] = "变更一"
    queued = deliver()
    job = scan()["active_job_id"]
    assert job == queued["build_job_id"]
    gateway.tables_rows[0]["table_comment"] = "变更二"
    second = deliver()
    gateway.tables_rows[0]["table_comment"] = "变更三"
    last = deliver()
    assert scan()["total"] == 2
    assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    page = scan()
    assert page["total"] == 3 and page["active_job_id"] == last["build_job_id"]
    execute(client, last["build_job_id"])
    final = scan()
    assert final["current"]["b_version"] == last["batch_id"]
    assert final["report"]["target_snapshot_id"] == last["batch_id"]
    assert scan()["total"] == 3
    with factory() as session:
        merged = session.get(BackgroundJob, second["build_job_id"])
        assert merged.state == "pending_dispatch" and not merged.result_json


def test_current_missing_column_blocks_strict_then_publishes_local_quarantine(warehouse, tmp_path):
    from test_build_diff import NET, REFUND, _next
    from test_build_sources import prepare_warehouse

    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, gateway, factory, _ = warehouse
    state = client.app.state
    url = URL.replace("proj_kb", "proj_dw")
    prepare_warehouse(warehouse)
    first = submit(client, "full", url)
    execute(client, first)
    with factory() as session:
        uid = session.get(BackgroundJob, first).user_id

    def read():
        return read_release(state.engine, state.settings, "proj_dw", user_id=uid)

    base = read()
    assert base.manifest["evidence"][REFUND]["sql_eligible"]
    next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")[
        "column_name"
    ] = "refund_new"
    _next(warehouse)

    def check():
        view = read()
        assert not view.manifest["evidence"][REFUND]["sql_eligible"]
        assert view.manifest["evidence"][NET]["sql_eligible"]
        assert all(c["source"] != REFUND for c in view.manifest["chunks"])
        return view.release_id

    assert check() == base.release_id
    state.settings.build_strict_isolation = True
    blocked = submit(client, url=url)
    page = client.get(url, params=dict(job_id=blocked, risk="L3")).json()["data"]
    assert page["items"][0]["failure"] == "BUILD_POLICY_BLOCKED"
    assert page["report"]["gate"] == "blocked" and len(page["report"]["entries"]) == 1
    assert check() == base.release_id
    state.settings.build_strict_isolation = False
    # Fork an identical release and candidate before the project-level deduplication check.
    from shutil import copyfile

    from semantica_agent.db.engine import create_db_engine
    from semantica_agent.modules.builds.indexes import open_reader
    from semantica_agent.modules.projects.models import Project

    replica = tmp_path / "full.sqlite3"
    copyfile(state.engine.url.database, replica)
    engine = create_db_engine(f"sqlite:///{replica}")
    engine.update_execution_options(zone_a_root=state.settings.resolved_zone_a_snapshot_root)

    def records():
        view = read()
        with factory() as s:
            project = s.get(Project, "proj_dw")
        reader = open_reader(state.settings, state.engine, project, view.manifest["index_config"])
        return view.manifest, reader.stores.get("vectors", view.release_id)["rows"]

    original = state.engine
    try:
        state.engine = engine
        execute(client, submit(client, "full", url))
        full = records()
    finally:
        state.engine = original
        engine.dispose()
    job = submit(client, url=url)
    execute(client, job)
    assert check() != base.release_id
    assert full == records()
    from sqlalchemy import select

    from semantica_agent.modules.builds.models import RuntimeDisable

    with factory() as session:
        assert session.scalar(select(RuntimeDisable).filter_by(project_id="proj_dw")) is None
    assert submit(client, "full", url) == job
    assert client.get(url, params=dict(job_id=blocked)).json()["data"]["report"]["stale"]
    isolated = check()
    missing, proof = client.get(url).json()["data"]["root_cause_groups"]
    assert missing["cause_code"] == "b1_missing_column"
    assert proof["cause_code"] == "join_proof"
    next(r for r in gateway.tables_rows if r["column_name"] == "refund_new")[
        "column_name"
    ] = "refund_ticket_cnt"
    _next(warehouse)
    assert check() == isolated
    assert client.get(url).json()["data"]["root_cause_groups"] == [proof]


def test_approved_commit_dispatches_only_after_git(kb):
    from test_snapshot_approval import anchor, approve, proposal

    from semantica_agent.modules.builds.events import drain

    client, settings = kb
    engine = client.app.state.engine
    first = publish_version(client, settings)
    execute(client, submit(client, "full"))
    draft = proposal(
        client,
        evidence_items=[
            dict(anchor(first), target_ref="concept:air__order_code", start_line=2, end_line=3)
        ],
    )
    assert approve(client, draft).is_success
    drain(engine, settings)
    assert client.get(URL).json()["data"]["total"] == 1
    response = client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    )
    assert response.is_success
    drain(engine, settings)
    job = client.get(URL).json()["data"]["active_job_id"]
    assert job == response.json()["data"]["build_job_id"]
    execute(client, job)
    assert client.get(URL).json()["data"]["current"]["c_commit"] != "empty_tree"


def test_tightened_deletion_limit_after_import(warehouse):
    from test_build_diff import _next
    from test_zone_b_publication import BASE, CONFIG

    client, gateway, _, _ = warehouse
    url = URL.replace("proj_kb", "proj_dw")
    # Allow the 3 -> 2 snapshot through S05 before tightening the S07 policy.
    relaxed = dict(CONFIG, max_deletions=1, max_table_drop_ratio=0.5, max_column_drop_ratio=0.5)
    assert client.put(BASE + "/config", json=relaxed).is_success
    gateway.tables_rows.append(dict(gateway.tables_rows[0], table_id=123, table_name="tmp_new"))
    _next(warehouse)
    original = submit(client, "full", url)
    execute(client, original)
    gateway.tables_rows.pop()
    _next(warehouse)
    tightened = dict(CONFIG, max_deletions=0, max_table_drop_ratio=0.10, max_column_drop_ratio=0.15)
    assert client.put(BASE + "/config", json=tightened).is_success
    for mode in ("incremental", "full"):
        job = submit(client, mode, url)
        page = client.get(url, params=dict(job_id=job)).json()["data"]
        assert page["current"]["job_id"] == original
        assert page["report"]["counts"]["REMOVED"] == 1
        assert page["report"]["gate"] == "blocked"
