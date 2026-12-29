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


def test_repeated_full_delivery_does_not_switch_current_or_load_build_manifests_in_history(
    warehouse,
):
    client, _, factory, _ = warehouse
    live = _publish(warehouse)
    new = _next(warehouse)
    assert new["b_version"] != live["b_version"]
    page = _scan(client)
    assert page["total"] == 1 and page["active_job_id"] is None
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
    assert not any("knowledge_builds.manifest" in stmt for stmt in queries)
    assert page["latest_b_version"] == new["b_version"] and page["b_index_equivalent"]
    assert page["latest_c_commit"] == live["c_commit"]
    zones = {row["zone"]: row for row in page["current"]["index_zones"]}
    assert set(zones) == {"B", "C"}
    assert all(v["graph_count"] > 0 and v["chunk_count"] > 0 for v in zones.values())
    assert sum(v["graph_count"] for v in zones.values()) == live["graph_total"]
    assert sum(v["chunk_count"] for v in zones.values()) == live["chunk_total"]
    assert page["current"]["published_at"]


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
