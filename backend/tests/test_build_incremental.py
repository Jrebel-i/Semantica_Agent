"""S07.2 incremental publication, automatic outbox and failure boundaries."""

from copy import deepcopy

import pytest
from sqlalchemy import select
from test_build_sources import compile_project, prepare_warehouse
from test_document_snapshots import ZONE, confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_snapshot_approval import anchor, approve, proposal
from test_zone_b_publication import BASE, CONFIG
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import NET, RATIO, REFUND, _next, _report

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.policy import restrict
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project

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


def test_report_for_reads_legacy_report_without_table_details(kb):
    import json

    from semantica_agent.modules.builds.models import Build

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    confirm(client, settings, stage(client, "新增", filename="hotel.md"))
    job = submit(client)
    execute(client, job)
    expected = client.get(URL, params={"job_id": job}).json()["data"]["report"]
    with create_session_factory(client.app.state.engine).begin() as session:
        build = session.get(Build, job)
        legacy = json.loads(build.report_json)
        legacy.update(entries=[{"table_ref": "legacy"}], next_cursor=50)
        build.report_json = json.dumps(legacy)
    report = client.get(URL, params={"job_id": job}).json()["data"]["report"]
    assert "entries" not in report and "next_cursor" not in report
    assert report == expected


def test_authenticated_delivery_events_coalesce_behind_active_job(warehouse):
    import json

    from test_zone_b_publication import pull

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
    page = client.get(url, params=dict(job_id=blocked)).json()["data"]
    assert page["items"][0]["failure"] == "BUILD_POLICY_BLOCKED"
    assert page["report"]["gate"] == "blocked"
    assert page["report"]["counts"] == dict(UNCHANGED=2, MODIFIED=1, ADDED=0, REMOVED=0)
    assert REFUND in page["report"]["disabled"] and NET not in page["report"]["disabled"]
    assert check() == base.release_id
    state.settings.build_strict_isolation = False
    # Fork an identical release and candidate before the project-level deduplication check.
    from shutil import copyfile

    from semantica_agent.db.engine import create_db_engine
    from semantica_agent.modules.builds.indexes import open_reader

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
    from semantica_agent.modules.builds.models import RuntimeDisable

    with factory() as session:
        assert session.scalar(select(RuntimeDisable).filter_by(project_id="proj_dw")) is None
    assert submit(client, "full", url) == job
    assert client.get(url, params=dict(job_id=blocked)).json()["data"]["report"]["stale"]
    isolated = check()
    missing, proof = client.get(url).json()["data"]["root_cause_groups"]
    assert missing["cause_code"] == "b1_missing_column"
    assert proof["cause_code"] == "join_proof"
    next(r for r in gateway.tables_rows if r["column_name"] == "refund_new")["column_name"] = (
        "refund_ticket_cnt"
    )
    _next(warehouse)
    assert check() == isolated
    assert client.get(url).json()["data"]["root_cause_groups"] == [proof]


def test_approved_commit_dispatches_only_after_git(kb):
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


def test_verified_deletion_and_addition_skip_intermediate_batch(warehouse):
    client, gateway, _, _ = warehouse
    relaxed = dict(CONFIG, max_deletions=1, max_table_drop_ratio=1, max_column_drop_ratio=1)
    assert client.put(BASE + "/config", json=relaxed).is_success
    first = _next(warehouse)
    gateway.tables_rows.pop()
    _next(warehouse)
    gateway.tables_rows.append(dict(gateway.tables_rows[0], table_id=120, table_name="tmp_new"))
    report = _report(client, first, _next(warehouse))
    assert report["counts"] == dict(ADDED=1, REMOVED=1, MODIFIED=0, UNCHANGED=1)


def test_new_mentions_use_term_and_scope_and_withdrawal_retires_reviewed_links(kb):
    client, settings = kb
    first = publish_version(client, settings)
    target = "concept:air__order_code"
    draft = proposal(
        client, evidence_items=[dict(anchor(first), target_ref=target, start_line=2, end_line=3)]
    )
    assert approve(client, draft).is_success
    assert client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    ).is_success
    before = compile_project(client)
    from test_document_migration import _FakeDualModelClient

    class OtherScope(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0]["applicable_scope"] = "财务订单"
            return result

    client.app.state.zone_a_migration_client = OtherScope()
    confirm(client, settings, stage(client, "财务", filename="finance.md"))
    scoped = compile_project(client)
    assert target not in _report(client, before, scoped)["affected"]
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    confirm(client, settings, stage(client, "补充", filename="new.md"))
    added = compile_project(client)
    report = _report(client, before, added)
    assert target in report["affected"] and report["documents"]
    assert not report["disabled"]
    assert client.patch(
        ZONE + "/documents/" + first["doc_id"] + "/flags", json={"is_deprecated": True}
    ).is_success
    with create_session_factory(client.app.state.engine)() as session:
        current = compile_sources(
            session, settings, session.get(Project, "proj_kb"), allow_stale=True
        )
    report = _report(client, added, current)
    assert target in report["affected"] and "撤回" in str(report["documents"])
    truncated = deepcopy(added)
    truncated["documents"].clear()
    with pytest.raises(ValueError):
        _report(client, added, truncated)
    assert before["mentions"][0]["mention_id"] in report["affected"]
    assert first["doc_id"] not in next(n for n in current["graph"] if n["id"] == target)["sources"]


def test_only_committed_remap_against_exact_snapshot_can_repair_a_removed_column(warehouse):
    from semantica_agent.modules.distillation.models import DistillationRevision

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    missing = _next(warehouse)
    delta = _report(client, first, missing)
    assert REFUND in delta["disabled"] and not missing["evidence"][REFUND]["sql_eligible"]
    published = deepcopy(missing)
    restrict(published, delta["disabled"])
    zone = "/api/v1/knowledge/proj_dw/zone-c"
    preview = client.post(
        zone + "/mapping-ledger/preview",
        json=dict(
            batch_id=missing["b_version"],
            commit_sha=missing["c_commit"],
            action="remap",
            dataset="air.sales",
            field="refunded",
            column="refunded_ticket_cnt",
        ),
    )
    assert preview.is_success, preview.text
    data = preview.json()["data"]
    response = client.post(
        zone + "/drafts",
        json=dict(
            operation="update",
            file_path=data["file_path"],
            base_commit=data["base_commit"],
            yaml_content=data["yaml_content"],
            mapping_batch_id=missing["b_version"],
            mapping_commit_sha=missing["c_commit"],
        ),
    )
    assert response.is_success, response.text
    with factory() as session:
        rev = session.scalars(
            select(DistillationRevision).order_by(DistillationRevision.created_at.desc())
        ).first()
        proposal_id = rev.proposal_id
        approval = dict(
            action="approve", expected_revision=1, expected_manifest_sha256=rev.manifest_sha256
        )
    assert client.post(
        f"/api/v1/distillation/proj_dw/items/{proposal_id}/decide", json=approval
    ).is_success
    assert compile_project(client, "proj_dw") == missing
    response = client.post(zone + "/commits", json={"proposal_id": proposal_id, "revision": 1})
    assert response.is_success, response.text
    fixed = compile_project(client, "proj_dw")
    for prior in (first, published):
        delta = _report(client, prior, fixed)
        for ref in ("field:air.sales.refunded", REFUND, RATIO, "metric:air__net_ticket_cnt"):
            assert ref not in delta["disabled"] and fixed["evidence"][ref]["sql_eligible"]
    later = _next(warehouse)
    assert REFUND not in _report(client, published, later)["disabled"]


def test_disabled_lineage_is_local_to_tables(warehouse):
    client, gateway, _, _ = warehouse
    assert client.put(BASE + "/config", json={**CONFIG, "include_lineage": False}).is_success
    gateway.tables_rows[0]["data_type"] = "INT"
    before = _next(warehouse)
    gateway.tables_rows[0]["data_type"] = "BIGINT"
    report = _report(client, before, _next(warehouse))
    assert report["impact_known"] and report["unknown_lineage_tables"]
    assert not report["disabled"]
