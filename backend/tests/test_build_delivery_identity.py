"""B delivery provenance, repeated full snapshots and publication races."""

import json

import pytest
from sqlalchemy import event
from test_build_incremental import execute, submit
from test_build_sources import prepare_warehouse
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.builds.indexes import LocalStores
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.warehouse.models import DtbPullBatch

URL = "/api/v1/builds/proj_dw/jobs"


def _page(client):
    reply = client.get(URL)
    assert reply.is_success, reply.text
    return reply.json()["data"]


def _scan(client):
    state = client.app.state
    drain(state.engine, state.settings)
    return _page(client)


def _publish(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse, without_grain=True)
    execute(client, submit(client, "full", URL))
    return _page(client)["current"]


def test_repeated_full_delivery_verifies_only_the_current_manifest(
    warehouse,
):
    client, gateway, factory, _ = warehouse
    _publish(warehouse)
    gateway.tables_rows[0]["table_comment"] = "新版本"
    _next(warehouse)
    execute(client, _scan(client)["active_job_id"])
    live = _page(client)["current"]
    new = _next(warehouse)
    assert new["b_version"] != live["b_version"]
    page = _scan(client)
    assert page["total"] == 2 and page["active_job_id"] is None
    assert page["current"]["release_id"] == live["release_id"]
    with factory() as db:
        batch = db.get(DtbPullBatch, new["b_version"])
        job = db.get(BackgroundJob, batch.build_job_id)
        assert job.state == "succeeded"
        assert json.loads(job.result_json) == {"equivalent_to": live["job_id"]}

    queries = []
    engine = client.app.state.engine

    def capture(conn, cursor, statement, params, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        page = _page(client)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert sum("knowledge_builds.manifest" in stmt for stmt in queries) == 1
    assert page["latest_b_version"] == new["b_version"] and page["b_index_equivalent"]
    assert page["latest_c_commit"] == live["c_commit"]
    zones = {row["zone"]: row for row in page["current"]["index_zones"]}
    assert set(zones) == {"B", "C"}
    assert all(v["graph_count"] > 0 and v["chunk_count"] > 0 for v in zones.values())
    assert sum(v["graph_count"] for v in zones.values()) == live["graph_total"]
    assert sum(v["chunk_count"] for v in zones.values()) == live["chunk_total"]
    assert page["current"]["published_at"]


def test_history_and_freshness_require_the_same_verified_receipt(warehouse):
    from semantica_agent.modules.builds.delivery_identity import matches_snapshot
    from semantica_agent.modules.warehouse.models import DtbPullConfig
    from semantica_agent.modules.warehouse.snapshot_store import digest

    client, _, factory, _ = warehouse
    live = _publish(warehouse)
    middle = _next(warehouse)["b_version"]
    assert _scan(client)["b_index_equivalent"]
    with factory.begin() as db:
        job = db.get(BackgroundJob, db.get(DtbPullBatch, middle).build_job_id)
        payload = job.payload_json
        job.payload_json = json.dumps(dict(json.loads(payload), batch_id="other"))
    assert not _page(client)["b_index_equivalent"]
    with factory.begin() as db:
        job = db.get(BackgroundJob, db.get(DtbPullBatch, middle).build_job_id)
        job.payload_json = payload
        job.result_json = json.dumps({"equivalent_to": live["job_id"], "extra": True})
    assert not _page(client)["b_index_equivalent"]
    with factory.begin() as db:
        job = db.get(BackgroundJob, db.get(DtbPullBatch, middle).build_job_id)
        job.result_json = json.dumps({"equivalent_to": live["job_id"]})
    _next(warehouse)
    assert _scan(client)["b_index_equivalent"]
    with factory() as db:
        args = (db, "proj_dw", live["b_version"], middle)
        assert not matches_snapshot(*args)
        assert matches_snapshot(*args, require_latest=False, release_id=live["release_id"])
        assert not matches_snapshot(*args, require_latest=False, release_id="other")
        batch = db.get(DtbPullBatch, middle)
        receipt = db.get(BackgroundJob, batch.build_job_id)
        receipt.result_json = json.dumps({"equivalent_to": "other"})
        assert not matches_snapshot(*args, require_latest=False)
        receipt.result_json = json.dumps({"equivalent_to": live["job_id"]})
        changed = json.loads(batch.manifest_json)
        changed["tables"][0]["schema_meta_hash"] = "0" * 64
        batch.manifest_json = json.dumps(changed)
        batch.manifest_sha256 = digest(changed)
        receipt.payload_json = json.dumps(
            dict(json.loads(payload), manifest_sha256=batch.manifest_sha256)
        )
        db.flush()
        assert not matches_snapshot(*args, require_latest=False)
    with factory() as db:
        db.get(DtbPullConfig, "proj_dw").scope_epoch += 1
        db.flush()
        assert not matches_snapshot(db, "proj_dw", live["b_version"], middle, require_latest=False)


@pytest.mark.parametrize("change", ["config", "git_head", "scope"])
def test_equivalent_delivery_rechecks_live_inputs_under_lock(warehouse, monkeypatch, change):
    from semantica_agent.modules.builds import indexes, usecases
    from semantica_agent.modules.operations.models import InfraService
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, _, factory, _ = warehouse
    if change == "config":
        from semantica_agent.modules.iam.usecases import _utc_now

        with factory.begin() as db:
            db.merge(
                InfraService(
                    service_id="embedding",
                    display_name="测试嵌入",
                    component="embedding",
                    version=1,
                    created_at=_utc_now(),
                    updated_at=_utc_now(),
                )
            )
        original_config = indexes.index_config

        def versioned_config(*args):
            return dict(original_config(*args), services={"embedding": 1})

        monkeypatch.setattr(indexes, "index_config", versioned_config)
    live = _publish(warehouse)
    bid = _next(warehouse)["b_version"]
    lock = usecases.lock_project

    def change_before_lock(session, pid):
        with factory.begin() as db:
            if change == "git_head":
                db.get(Project, pid).git_head = "a" * 40
            elif change == "scope":
                db.get(DtbPullConfig, pid).scope_epoch += 1
            else:
                db.get(InfraService, "embedding").version += 1
        lock(session, pid)

    monkeypatch.setattr(usecases, "lock_project", change_before_lock)
    assert _scan(client)["current"] == live
    with factory() as db:
        event_job = db.get(BackgroundJob, db.get(DtbPullBatch, bid).build_job_id)
        assert event_job.state == "pending_dispatch" and not event_job.result_json


def test_upgrade_rejects_legacy_queue_without_rewriting_manifest(warehouse):
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import digest

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse, without_grain=True)
    job_id = submit(client, "full", URL)
    with factory.begin() as db:
        build = db.get(Build, job_id)
        frozen = json.loads(build.manifest)
        del frozen["b_content_sha256"]
        legacy = json.dumps(frozen, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        build.manifest = legacy
        db.get(BackgroundJob, job_id).input_version = digest(legacy)
    state = client.app.state
    assert run_claimed_job(state.engine, job_id, settings=state.settings) == "failed"
    with factory() as db:
        assert db.get(BackgroundJob, job_id).error_code == "BUILD_MANIFEST_UPGRADE_REQUIRED"
        assert db.get(Build, job_id).manifest == legacy


def test_redelivery_during_build_keeps_verified_pinned_batch_and_coalesces_follow_up(warehouse):
    client, gateway, _, _ = warehouse
    _publish(warehouse)
    gateway.tables_rows[0]["table_comment"] = "下单渠道"
    pinned = _next(warehouse)
    job = _scan(client)["active_job_id"]
    assert job
    latest = _next(warehouse)
    execute(client, job)
    page = _scan(client)
    assert page["total"] == 2 and not page["active_job_id"]
    assert page["current"]["b_version"] == pinned["b_version"]
    assert page["latest_b_version"] == latest["b_version"]
    assert page["b_index_equivalent"] and page["current"]["reused_chunks"] > 0


def test_same_delivery_after_a_permanent_failure_catches_up_and_respects_manual_rollback(
    warehouse, monkeypatch
):
    client, gateway, _, _ = warehouse
    original = _publish(warehouse)
    gateway.tables_rows[0]["table_comment"] = "到达时间"
    _next(warehouse)
    job = _scan(client)["active_job_id"]
    state = client.app.state
    with monkeypatch.context() as patch:
        patch.setattr(LocalStores, "embed", lambda *_: [])
        run_claimed_job(state.engine, job, settings=state.settings)
    failed = _page(client)
    assert failed["current"] == original and not failed["active_job_id"]
    _next(warehouse)
    execute(client, _scan(client)["active_job_id"])
    live = _page(client)["current"]
    assert live["release_id"] != original["release_id"]
    url = URL.removesuffix("/jobs") + "/snapshots/" + original["release_id"] + "/rollback"
    assert client.post(url, json={"expected_release_id": live["release_id"]}).is_success
    _next(warehouse)
    page = _scan(client)
    assert not page["active_job_id"] and page["current"] == original
    assert page["total"] == 3 and not page["b_index_equivalent"]


def test_consecutive_rollbacks_pause_repeated_delivery_until_a_new_publication(warehouse):
    client, gateway, factory, _ = warehouse
    first = _publish(warehouse)

    def publish_change(comment):
        gateway.tables_rows[0]["table_comment"] = comment
        _next(warehouse)
        execute(client, _scan(client)["active_job_id"])
        return _page(client)["current"]

    def rollback(live, target):
        url = URL.removesuffix("/jobs") + f"/snapshots/{target['release_id']}/rollback"
        reply = client.post(url, json={"expected_release_id": live["release_id"]})
        assert reply.is_success, reply.text

    second = publish_change("第二版")
    third = publish_change("第三版")
    rollback(third, second)
    rollback(second, first)
    repeated = _next(warehouse)["b_version"]
    page = _scan(client)
    assert page["current"] == first and page["active_job_id"] is None
    with factory() as db:
        job = db.get(BackgroundJob, db.get(DtbPullBatch, repeated).build_job_id)
        assert (job.state, job.error_code) == ("needs_reconcile", "ROLLBACK_PAUSED")

    rollback(first, second)
    rollback(second, first)
    _next(warehouse)
    assert _scan(client)["active_job_id"] is None

    fourth = publish_change("新来源")
    rollback(fourth, first)
    assert publish_change("第三版")["release_id"] != third["release_id"]


@pytest.mark.parametrize("failures", [1, 3])
def test_transient_inference_failure_retries_only_up_to_job_limit(warehouse, monkeypatch, failures):
    from semantica_agent.modules.builds.index_http import TransientIndexError

    client, gateway, factory, _ = warehouse
    state = client.app.state
    original = _publish(warehouse)
    gateway.tables_rows[0]["table_comment"] = "业务线"
    _next(warehouse)
    job = _scan(client)["active_job_id"]
    assert job
    with monkeypatch.context() as patch:

        def unavailable(*_):
            raise TransientIndexError("temporary failure")

        patch.setattr(LocalStores, "embed", unavailable)
        for attempt in range(1, failures + 1):
            run_claimed_job(state.engine, job, settings=state.settings)
            assert _page(client)["current"] == original
            with factory() as db:
                record = db.get(BackgroundJob, job)
                assert record.state == (
                    "pending_dispatch" if attempt < record.max_attempts else "failed"
                )
                assert record.error_code == "BUILD_EMBEDDING_UNAVAILABLE"
    if failures == 1:
        execute(client, job)
        assert _scan(client)["current"]["job_id"] == job
    else:
        assert _scan(client)["active_job_id"] is None


def test_equivalent_delivery_is_usable_for_frozen_sources_but_does_not_grant_new_physical_evidence(
    warehouse,
):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evidence_sources import _authorized_project
    from semantica_agent.modules.distillation.evolution.promotion import PromotionPlanner
    from semantica_agent.modules.distillation.frozen_sources import freeze_sources
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

    client, gateway, factory, _ = warehouse
    state = client.app.state
    live = _publish(warehouse)
    pid = "proj_dw"
    with factory() as db:
        uid = db.get(BackgroundJob, live["job_id"]).user_id
    frozen = freeze_sources(
        state.engine,
        state.settings,
        user_id=uid,
        project_id=pid,
        release_id=live["release_id"],
        backend="postgresql",
    )

    def admit(db):
        assert not _authorized_project(db, uid, frozen, state.settings)
        planner = PromotionPlanner(db, pid, uid, state.settings)
        planner.discover()
        for bid in (live["b_version"], delivered):
            catalog = PinnedZoneBCatalog.from_session(db, pid, bid, actor_user_id=uid)
            assert catalog.b_snapshot_ref == bid

    def reject(db):
        with pytest.raises(AppError, match="冻结版本"):
            _authorized_project(db, uid, frozen, state.settings)
        with pytest.raises(AppError, match="请先发布最新"):
            PromotionPlanner(db, pid, uid, state.settings).discover()
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, pid, live["b_version"], actor_user_id=uid)

    delivered = _next(warehouse)["b_version"]
    with factory() as db:
        reject(db)
    assert _scan(client)["b_index_equivalent"]
    with factory() as db:
        admit(db)
        receipt = db.get(BackgroundJob, db.get(DtbPullBatch, delivered).build_job_id)
        receipt.result_json = json.dumps({"equivalent_to": "other"})
        db.flush()
        reject(db)
    gateway.tables_rows[0]["table_comment"] = "真实变更"
    _next(warehouse)
    with factory() as db:
        reject(db)


def test_same_timestamp_chained_rollback_and_build_job_receipt_checks(warehouse):
    from semantica_agent.modules.builds.delivery_identity import (
        equivalent_release,
        matches_snapshot,
        verify_equivalent_receipt,
    )
    from semantica_agent.modules.builds.models import Build, Rollback
    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.iam.usecases import _utc_now

    client, gateway, factory, _ = warehouse
    r1 = _publish(warehouse)
    gateway.tables_rows[0]["table_comment"] = "版本二"
    _next(warehouse)
    execute(client, _scan(client)["active_job_id"])
    r2 = _page(client)["current"]
    gateway.tables_rows[0]["table_comment"] = "版本三"
    _next(warehouse)
    execute(client, _scan(client)["active_job_id"])
    r3 = _page(client)["current"]

    # Roll back R3 -> R2 -> R1 -> R2 -> R1 with identical timestamps to verify BFS
    # cannot get trapped by UUID ordering or equal timestamps.
    same_ts = _utc_now()
    for target_rel in (r2["release_id"], r1["release_id"], r2["release_id"], r1["release_id"]):
        resp = client.post(
            f"/api/v1/builds/proj_dw/snapshots/{target_rel}/rollback",
            json={"expected_release_id": _page(client)["current"]["release_id"]},
        )
        assert resp.is_success, resp.text
    with factory.begin() as db:
        for row in db.query(Rollback).filter_by(project_id="proj_dw").all():
            row.created_at = same_ts
    with factory() as db:
        r1_view = baseline(db, "proj_dw", r1["release_id"])
        r3_view = baseline(db, "proj_dw", r3["release_id"])
        fake_evidence = {
            ref: {**row, "batch_id": "dtb_repeat_r3"}
            if row.get("batch_id") == r3["b_version"]
            else row
            for ref, row in r3_view["evidence"].items()
        }
        fake_r3 = dict(
            r3_view,
            b_version="dtb_repeat_r3",
            manifest_sha256="f" * 64,
            evidence=fake_evidence,
        )
        assert equivalent_release(db, r1["release_id"], r1_view, fake_r3) == r3["release_id"]
        # require_latest=False accepts the pinned batch itself under verified current release.
        assert matches_snapshot(
            db, "proj_dw", r1["b_version"], r1["b_version"],
            release_id=r1["release_id"], require_latest=False,
        )
        # verify_equivalent_receipt rejects a build whose own BackgroundJob is failed.
        b_job = db.get(BackgroundJob, r1["job_id"])
        orig_state = b_job.state
        b_job.state = "failed"
        db.flush()
        build = db.get(Build, r1["job_id"])
        batch = db.get(DtbPullBatch, r2["b_version"])
        assert not verify_equivalent_receipt(db, "proj_dw", build, batch)
        b_job.state = orig_state


def test_warehouse_no_b_first_delivery_not_misclassified_as_upgrade(warehouse):
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import digest

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse, without_grain=True)
    job_id = submit(client, "full", URL)
    with factory.begin() as db:
        build = db.get(Build, job_id)
        frozen = json.loads(build.manifest)
        frozen["b_version"] = None
        frozen.pop("b_content_sha256", None)
        no_b = json.dumps(frozen, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        build.manifest = no_b
        build.b_version = None
        db.get(BackgroundJob, job_id).input_version = digest(no_b)
    state = client.app.state
    assert run_claimed_job(state.engine, job_id, settings=state.settings) == "failed"
    with factory() as db:
        assert db.get(BackgroundJob, job_id).error_code == "BUILD_INPUT_CHANGED"
