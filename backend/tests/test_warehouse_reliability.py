"""Regression coverage for interrupted pulls and warehouse API input boundaries."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_dtb_pull import PROJECT_PULL_SECRET, FakeDtbGatewayClient
from warehouse_gateway_helpers import bind_metadata_source, metadata_clients, pull_metadata

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.warehouse import usecases
from semantica_agent.modules.warehouse.grain import list_grain_declarations
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.scheduler import run_due_pulls

PULL = "/api/v1/builds/proj_dw/dtb-pull"
GRAIN = "/api/v1/knowledge/proj_dw/zone-b/grain-declarations"
DEADLINE = "DTB_PULL_DEADLINE_EXCEEDED"


@pytest.fixture
def warehouse(migrated_settings_factory):
    gateway = FakeDtbGatewayClient()
    with metadata_clients(migrated_settings_factory, gateway) as (
        client,
        settings,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        engine = client.app.state.engine
        with TestClient(client.app, raise_server_exceptions=False, headers=maint) as api:
            yield api, settings, gateway, create_session_factory(engine)


def pause_manual(api, gateway):
    gateway.mode = "poll_pending"
    batch = pull_metadata(api, api.headers, json={})
    assert batch["status"] == "polling"
    gateway.mode = "ok"
    gateway.submit_calls.clear()
    gateway.poll_calls.clear()
    return batch["batch_id"]


def test_expired_manual_pull_releases_due_slot_for_next_scan(warehouse):
    api, settings, gateway, sessions = warehouse
    batch_id = pause_manual(api, gateway)
    slot = datetime.now(UTC).replace(hour=2, minute=0, second=0, microsecond=0) + timedelta(days=1)
    with sessions.begin() as db:
        db.get(DtbPullBatch, batch_id).deadline_at = slot
    run_due_pulls(api.app.state.engine, settings, gateway, now=slot)
    with sessions() as db:
        batch = db.get(DtbPullBatch, batch_id)
        assert (batch.status, batch.error_code) == ("failed", DEADLINE)
        assert db.get(DtbPullConfig, "proj_dw").last_scheduled_at is None
    assert not (gateway.submit_calls or gateway.poll_calls or gateway.download_calls)
    assert (
        run_due_pulls(api.app.state.engine, settings, gateway, now=slot + timedelta(minutes=1)) == 0
    )
    with sessions() as db:
        scheduled = db.scalars(select(DtbPullBatch).filter_by(trigger_mode="scheduled")).one()
        assert scheduled.status == "succeeded"
    assert len(gateway.submit_calls) == 2


def test_manual_poll_resumes_with_existing_key(warehouse):
    api, settings, gateway, sessions = warehouse
    batch_id = pause_manual(api, gateway)
    assert run_due_pulls(api.app.state.engine, settings, gateway) == 0
    assert gateway.poll_calls == ["qk_tbl_1", "qk_tsk_2"]
    assert [call["template_id"] for call in gateway.submit_calls] == ["metadata_tasks_v1"]
    with sessions() as db:
        assert db.get(DtbPullBatch, batch_id).status == "succeeded"


@pytest.mark.parametrize("stage", ["init", "submit_tables", "submit_tasks"])
def test_expired_interrupted_submission(warehouse, stage):
    api, settings, gateway, sessions = warehouse
    batch_id = pause_manual(api, gateway)
    with sessions.begin() as db:
        batch = db.get(DtbPullBatch, batch_id)
        batch.status = "submitted"
        batch.current_stage = stage
        batch.table_query_key = None
        batch.deadline_at = datetime.now(UTC) - timedelta(minutes=1)
    resume = f"{PULL}/batches/{batch_id}/resume"
    if stage == "init":
        result = api.post(resume, json={})
        assert result.status_code == 200
        assert result.json()["data"]["error_code"] == DEADLINE
        expected = ("failed", DEADLINE)
    else:
        run_due_pulls(api.app.state.engine, settings, gateway)
        run_due_pulls(api.app.state.engine, settings, gateway)
        expected = ("needs_reconcile", "DTB_SUBMIT_OUTCOME_UNKNOWN")
    with sessions() as db:
        batch = db.get(DtbPullBatch, batch_id)
        assert (batch.status, batch.error_code) == expected
    assert len(gateway.submit_calls) == 0
    assert not (gateway.poll_calls or gateway.download_calls)
    if stage != "init":
        blind = api.post(resume, json={})
        assert blind.status_code == 409


@pytest.mark.parametrize(
    ("after", "mode"),
    [
        ("submit_async_query", "ok"),
        ("submit_async_query", "submit_unknown"),
        ("poll_query_result", "ok"),
        ("poll_query_result", "poll_auth_200"),
        ("download_query_artifact", "ok"),
        ("download_query_artifact", "incomplete_download"),
    ],
)
def test_deadline_between_gateway_calls(warehouse, monkeypatch, after, mode):
    api, settings, gateway, _ = warehouse
    gateway.mode = mode
    clock = datetime.now(UTC)
    monkeypatch.setattr(usecases, "_utc_now", lambda now: now or clock)
    original = getattr(gateway, after)

    def expire(**kwargs):
        nonlocal clock
        try:
            return original(**kwargs)
        finally:
            clock += timedelta(seconds=settings.dtb_pull_deadline_seconds)

    monkeypatch.setattr(gateway, after, expire)
    batch = pull_metadata(api, api.headers, json={})
    if mode == "submit_unknown":
        assert batch["status"] == "needs_reconcile"
        assert batch["error_code"] == "DTB_SUBMIT_OUTCOME_UNKNOWN"
    else:
        assert (batch["status"], batch["error_code"]) == ("failed", DEADLINE)
    assert len(gateway.submit_calls) == 1
    assert gateway.poll_calls == ([] if after == "submit_async_query" else ["qk_tbl_1"])
    assert len(gateway.download_calls) == int(after == "download_query_artifact")


def test_revoked_manual_initiator_cannot_resume_live_but_expired_batch_closes(warehouse):
    api, settings, gateway, sessions = warehouse
    batch_id = pause_manual(api, gateway)
    slot = datetime.now(UTC).replace(hour=2, minute=0, second=0, microsecond=0) + timedelta(days=1)
    with sessions.begin() as db:
        admin_user_id = db.scalar(select(IamUser.user_id).filter_by(role_id="admin"))
        assert admin_user_id is not None
        cfg = db.get(DtbPullConfig, "proj_dw")
        cfg.updated_by_user_id = admin_user_id
        batch = db.get(DtbPullBatch, batch_id)
        batch.triggered_by_user_id = "usr_maint"
        batch.deadline_at = slot
        maint = db.get(IamUser, "usr_maint")
        maint.status = "disabled"
    # Before deadline: revoked initiator must not resume external queries.
    assert (
        run_due_pulls(api.app.state.engine, settings, gateway, now=slot - timedelta(minutes=1)) == 1
    )
    assert not (gateway.submit_calls or gateway.poll_calls or gateway.download_calls)
    with sessions() as db:
        assert db.get(DtbPullBatch, batch_id).status == "polling"
    # Once expired: scheduler closes the batch cleanly with zero gateway calls and frees the slot.
    assert run_due_pulls(api.app.state.engine, settings, gateway, now=slot) == 1
    assert not (gateway.submit_calls or gateway.poll_calls or gateway.download_calls)
    with sessions() as db:
        batch = db.get(DtbPullBatch, batch_id)
        assert (batch.status, batch.error_code) == ("failed", DEADLINE)
    assert (
        run_due_pulls(api.app.state.engine, settings, gateway, now=slot + timedelta(minutes=1)) == 0
    )
    with sessions() as db:
        scheduled = db.scalars(select(DtbPullBatch).filter_by(trigger_mode="scheduled")).one()
        assert scheduled.status == "succeeded"


def test_expired_batch_still_fails_after_project_pull_key_unbound(warehouse):
    api, settings, gateway, sessions = warehouse
    batch_id = pause_manual(api, gateway)
    with sessions.begin() as db:
        batch = db.get(DtbPullBatch, batch_id)
        batch.status = "submitted"
        batch.current_stage = "init"
        batch.table_query_key = None
        batch.deadline_at = datetime.now(UTC) - timedelta(minutes=1)
        db.query(Credential).filter_by(owner_id="proj_dw").delete()
    result = api.post(f"{PULL}/batches/{batch_id}/resume", json={})
    assert result.status_code == 200, result.text
    assert (result.json()["data"]["status"], result.json()["data"]["error_code"]) == (
        "failed",
        DEADLINE,
    )
    assert not (gateway.submit_calls or gateway.poll_calls or gateway.download_calls)


def test_timeout_budget_propagates_and_multi_poll_respects_deadline(warehouse, monkeypatch):
    api, settings, gateway, sessions = warehouse
    clock = datetime.now(UTC)
    monkeypatch.setattr(usecases, "_utc_now", lambda now: now or clock)
    monkeypatch.setattr(settings, "dtb_pull_deadline_seconds", 10)
    monkeypatch.setattr(settings, "dtb_pull_poll_interval_seconds", 4.0)
    monkeypatch.setattr(settings, "dtb_pull_max_sync_polls", 5)
    sleeps = []
    monkeypatch.setattr(usecases.time, "sleep", lambda sec: sleeps.append(sec))
    timeouts = []

    class BudgetGateway(FakeDtbGatewayClient):
        def __init__(self):
            super().__init__()
            self.poll_step = 0

        def with_timeout(self, seconds: float):
            timeouts.append(round(seconds, 3))
            return self

        def submit_async_query(self, **kwargs):
            nonlocal clock
            clock += timedelta(seconds=1)
            return super().submit_async_query(**kwargs)

        def poll_query_result(self, **kwargs):
            nonlocal clock
            self.poll_step += 1
            clock += timedelta(seconds=3)
            if self.poll_step == 1:
                self.poll_calls.append(kwargs["query_key"])
                from semantica_agent.modules.warehouse.gateway import PollQueryResult

                return PollQueryResult(completed=False, progress=0.5)
            return super().poll_query_result(**kwargs)

        def download_query_artifact(self, **kwargs):
            nonlocal clock
            clock += timedelta(seconds=1)
            return super().download_query_artifact(**kwargs)

    budget_gw = BudgetGateway()
    api.app.state.dtb_gateway_client = budget_gw
    # Total budget 10s: submit_tables (10->9), poll1 RUNNING (9->6, sleep 4s -> clamped to 4s),
    # poll2 SUCCEEDED (6->3), download_tables (3->2), submit_tasks (2->1), poll3 (1->-2 expired).
    batch = pull_metadata(api, api.headers, json={})
    assert (batch["status"], batch["error_code"]) == ("failed", DEADLINE)
    assert timeouts[:4] == [10.0, 9.0, 6.0, 3.0]
    assert sleeps == [4.0]
    assert len(budget_gw.download_calls) == 1
    with sessions() as db:
        assert db.get(DtbPullBatch, batch["batch_id"]).snapshot_status != "staged_readonly"


def test_deadline_exceeded_during_lineage_parsing_commits_no_snapshot(warehouse, monkeypatch):
    api, settings, gateway, sessions = warehouse
    clock = datetime.now(UTC)
    monkeypatch.setattr(usecases, "_utc_now", lambda now: now or clock)
    orig_lineage = usecases.parse_zone_b_lineage

    def slow_lineage(**kwargs):
        nonlocal clock
        clock += timedelta(seconds=settings.dtb_pull_deadline_seconds + 1)
        return orig_lineage(**kwargs)

    monkeypatch.setattr(usecases, "parse_zone_b_lineage", slow_lineage)
    batch = pull_metadata(api, api.headers, json={})
    assert (batch["status"], batch["error_code"]) == ("failed", DEADLINE)
    with sessions() as db:
        row = db.get(DtbPullBatch, batch["batch_id"])
        assert row.snapshot_status != "staged_readonly"


@pytest.mark.parametrize("zone", ["Asia//Tokyo", "Asia/Shanghai/", "../UTC", "   ", "x" * 65])
def test_invalid_timezone_returns_validation_error(warehouse, zone):
    api, *_ = warehouse
    result = api.put(f"{PULL}/config", json={"timezone": zone, "catalog_whitelist": ["hive"]})
    assert result.status_code == 422
    assert result.json()["code"] == "VALIDATION_ERROR"


def test_grain_page_does_not_overflow_database_offset(warehouse):
    api, _, _, sessions = warehouse
    batch = pull_metadata(api, api.headers, json={})
    assert batch["status"] == "succeeded"
    with sessions.begin() as db:
        db.get(DtbPullBatch, batch["batch_id"]).snapshot_status = "imported"
    result = api.get(GRAIN, params={"page": 10**18, "page_size": 50})
    assert result.status_code == 422
    assert result.json()["code"] == "VALIDATION_ERROR"
    # Internal callers can bypass the HTTP page bound.
    with sessions() as db:
        actor = resolve_job_actor(db, user_id="usr_maint", project_id="proj_dw", job_id="grain")
        page = list_grain_declarations(
            db,
            project_id="proj_dw",
            actor=actor,
            database="missing",
            table_name=None,
            state=None,
            page=10**18,
            page_size=50,
        )
        assert page["total"] == 0 and page["items"] == []
    for filters, total in [({}, 2), ({"database": "missing"}, 0)]:
        result = api.get(GRAIN, params={"page": 2, **filters})
        assert result.status_code == 200
        data = result.json()["data"]
        assert (data["items"], data["total"]) == ([], total)
