"""Exercise the periodic DTB entry point against migrated storage and the fake gateway."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_dtb_pull import PROJECT_PULL_SECRET, TEST_KEK, FakeDtbGatewayClient
from test_zone_c_git_commit import _bootstrap_admin_headers, _create_project

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.scheduler import latest_due_slot, run_due_pulls
from semantica_agent.modules.warehouse.usecases import (
    TriggerDtbPullInput,
    compute_next_cron_utc,
    cron_matches,
    parse_cron_expr,
    trigger_dtb_pull,
)

SLOT = datetime(2026, 12, 15, 18, tzinfo=UTC)


@pytest.mark.parametrize(
    "zone,now,expr",
    [
        ("America/New_York", "2026-03-08T06:59:59Z", "30 2 * * *"),
        ("America/New_York", "2026-11-01T05:31:00Z", "30 1 * * *"),
        ("Australia/Lord_Howe", "2026-04-04T14:46:00Z", "45 1 * * *"),
        ("Pacific/Apia", "2011-12-30T09:58:00Z", "0 0 * * *"),
        ("Pacific/Kwajalein", "1969-09-30T12:59:00Z", "45 1 * * *"),
        ("Africa/Monrovia", "1970-01-01T00:00:00Z", "0 0 * * *"),
        ("Asia/Shanghai", "2026-01-01T01:00:00Z", "5,20 1,9 * * 7"),
        ("Asia/Shanghai", "2026-01-01T01:00:00Z", "5,20,35 1,9 * * 7"),
        ("UTC", "2026-01-01T00:00:00Z", "0 0 10 2 *"),
        ("UTC", "2026-01-01T00:00:00Z", "1 0 10 2 *"),
        ("UTC", "2026-01-01T01:59:59Z", "0 2 * * *"),
        ("UTC", "2026-01-31T18:00:00Z", "0 23 29 2 *"),
        ("UTC", "2028-01-31T18:00:00Z", "0 23 29 2 2"),
        ("Asia/Kathmandu", "2026-01-31T18:02:00Z", "*/15 * * * *"),
    ],
)
def test_next_slot_equals_earliest_real_utc_minute_across_calendar_transitions(zone, now, expr):
    start = datetime.fromisoformat(now)
    local = ZoneInfo(zone)
    schedule = parse_cron_expr(expr)
    for n in range(1, 40 * 24 * 60 + 1):
        slot = start.replace(second=0) + timedelta(minutes=n)
        if cron_matches(schedule, slot.astimezone(local)):
            result = compute_next_cron_utc(expr, zone, now=start)
            assert datetime.fromisoformat(result) == slot
            break
    else:
        with pytest.raises(AppError, match="40 days"):
            compute_next_cron_utc(expr, zone, now=start)


@pytest.fixture
def schedule(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "dtb_pull_max_sync_polls": 1,
        }
    )
    app = create_app(settings)
    gateway = FakeDtbGatewayClient()
    app.state.dtb_gateway_client = gateway
    with TestClient(app) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        _create_project(client, headers, project_id="proj_dw", admin_user_id=uid)
        assert (
            client.put(
                "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
                headers=headers,
                json={"pull_key": PROJECT_PULL_SECRET},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/builds/proj_dw/dtb-pull/config",
                headers=headers,
                json={
                    "enabled": True,
                    "cron_expr": "0 2 * * *",
                    "timezone": "Asia/Shanghai",
                    "catalog_whitelist": ["hive.air_dw", "hive.hotel_dw"],
                },
            ).status_code
            == 200
        )
        sessions = create_session_factory(app.state.engine)
        with sessions.begin() as session:
            session.get(DtbPullConfig, "proj_dw").updated_at = SLOT - timedelta(days=2)

        def tick(now, *, manual=False):
            if manual:
                with sessions() as session:
                    actor = resolve_job_actor(session, user_id=uid, job_id="manual")
                return trigger_dtb_pull(
                    app.state.engine,
                    settings,
                    gateway,
                    "proj_dw",
                    TriggerDtbPullInput(),
                    actor=actor,
                    request_id="manual",
                    now=now,
                )
            from semantica_agent.modules.warehouse.snapshot_store import deliver_pending
            from semantica_agent.modules.warehouse.usecases import reconcile_delivered_batches

            result = run_due_pulls(app.state.engine, settings, gateway, now=now)
            deliver_pending(app.state.engine, settings)
            reconcile_delivered_batches(app.state.engine, settings)
            return result

        yield tick, sessions, gateway, uid


def test_late_tick_claims_one_local_slot_and_survives_replay(schedule):
    tick, sessions, gateway, uid = schedule
    tick(SLOT - timedelta(seconds=1))
    tick(SLOT + timedelta(minutes=6))
    assert not gateway.submit_calls
    tick(SLOT + timedelta(minutes=2))
    tick(SLOT + timedelta(minutes=3))
    assert len(gateway.submit_calls) == 2
    assert all(call["agent_key"] == PROJECT_PULL_SECRET for call in gateway.submit_calls)
    with sessions() as session:
        batch = session.scalars(select(DtbPullBatch)).one()
        assert batch.triggered_by_user_id == uid
        assert (batch.trigger_mode, batch.status) == ("scheduled", "succeeded")
        cfg = session.get(DtbPullConfig, "proj_dw")
        assert cfg.current_batch_id == batch.batch_id and batch.snapshot_status == "imported"
        assert batch.build_job_id
        assert cfg.last_scheduled_at.replace(tzinfo=UTC) == SLOT


def test_scheduled_breaker_keeps_previous_delivery(schedule, caplog, monkeypatch):
    from semantica_agent.modules.warehouse.scheduler import logger

    # Alembic fileConfig disables loggers created before the SQLite test template.
    monkeypatch.setattr(logger, "disabled", False)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    tick, sessions, gateway, _ = schedule
    assert tick(SLOT) == 0
    gateway.tables_rows.pop()
    assert tick(SLOT + timedelta(days=1)) == 1
    with sessions() as db:
        first, held = db.scalars(select(DtbPullBatch).order_by(DtbPullBatch.created_at)).all()
        assert db.get(DtbPullConfig, "proj_dw").current_batch_id == first.batch_id
        assert held.snapshot_status == "staged_readonly" and not held.build_job_id
        assert held.batch_id in caplog.text and "CIRCUIT_BREAKER_TRIGGERED" in caplog.text


def test_known_poll_resumes_without_resubmitting(schedule):
    tick, sessions, gateway, _ = schedule
    gateway.mode = "poll_pending"
    tick(SLOT)
    assert len(gateway.submit_calls) == 1
    gateway.mode = "ok"
    tick(SLOT + timedelta(minutes=1))
    assert gateway.poll_calls == ["qk_tbl_1", "qk_tbl_1", "qk_tsk_2"]
    with sessions() as session:
        assert session.scalars(select(DtbPullBatch)).one().status == "succeeded"


def test_unknown_submit_never_retried(schedule):
    tick, sessions, gateway, _ = schedule
    gateway.mode = "submit_unknown"
    tick(SLOT)
    tick(SLOT + timedelta(days=1))
    assert len(gateway.submit_calls) == 1
    with sessions() as session:
        assert session.scalars(select(DtbPullBatch)).one().status == "needs_reconcile"


@pytest.mark.parametrize("change", ["disabled", "archived", "knowledge_only", "revoked", "edited"])
def test_ineligible_projects_do_not_submit(schedule, change):
    tick, sessions, gateway, uid = schedule
    with sessions.begin() as session:
        cfg = session.get(DtbPullConfig, "proj_dw")
        if change == "disabled":
            cfg.enabled = False
        elif change == "archived":
            session.get(Project, "proj_dw").status = "archived"
        elif change == "knowledge_only":
            session.get(Project, "proj_dw").project_type = "knowledge_only"
        elif change == "revoked":
            session.get(IamUser, uid).status = "disabled"
        else:
            cfg.updated_at = SLOT + timedelta(seconds=1)
    tick(SLOT + timedelta(minutes=1))
    assert not gateway.submit_calls
    with sessions() as session:
        assert not session.scalar(select(DtbPullBatch))


@pytest.mark.parametrize("manual_first", [True, False])
def test_same_minute_manual_and_scheduled_share_one_batch(schedule, manual_first):
    tick, sessions, gateway, _ = schedule
    tick(SLOT, manual=manual_first)
    tick(SLOT + timedelta(seconds=10), manual=not manual_first)
    assert len(gateway.submit_calls) == 2
    with sessions() as session:
        batch = session.scalars(select(DtbPullBatch)).one()
        assert batch.trigger_mode == ("manual" if manual_first else "scheduled")
        assert session.get(DtbPullConfig, "proj_dw").last_scheduled_at.replace(tzinfo=UTC) == SLOT


@pytest.mark.parametrize(
    ("cron", "expected_offset"),
    [
        ("* * * * *", 0),
        ("55 1 * * *", 5),
        ("54 1 * * *", None),
        ("0 3 * * *", None),
    ],
)
def test_missed_minutes_coalesce_to_latest_slot(cron, expected_offset):
    config = DtbPullConfig(
        cron_expr=cron, timezone="Asia/Shanghai", updated_at=SLOT - timedelta(hours=1)
    )
    expected = SLOT - timedelta(minutes=expected_offset) if expected_offset is not None else None
    assert latest_due_slot(config, SLOT) == expected


@pytest.mark.parametrize("stage", ["tables", "tasks"])
def test_resume_crashed_download_from_query_key(schedule, stage):
    tick, sessions, gateway, _ = schedule
    fetch = gateway.download_query_artifact

    def interrupt(**kwargs):
        artifact = fetch(**kwargs)
        if kwargs["query_key"].startswith("qk_tbl") == (stage == "tables"):
            raise InterruptedError("Worker stopped before persisting attachment")
        return artifact

    gateway.download_query_artifact = interrupt
    assert tick(SLOT) == 1
    with sessions.begin() as session:
        batch = session.scalars(select(DtbPullBatch)).one()
        assert batch.status == "downloading" and batch.current_stage == f"download_{stage}"
        key = batch.table_query_key if stage == "tables" else batch.task_query_key
        assert gateway.download_calls[-1] == key
        batch.execution_id = "crashed"
        batch.execution_until = SLOT + timedelta(seconds=45)
    gateway.download_query_artifact = fetch
    calls = list(gateway.download_calls)
    tick(SLOT + timedelta(seconds=44))
    assert gateway.download_calls == calls
    tick(SLOT + timedelta(seconds=45))
    tick(SLOT + timedelta(minutes=1))
    with sessions() as session:
        batch = session.scalars(select(DtbPullBatch)).one()
        assert batch.status == "succeeded"
        assert gateway.download_calls == [batch.table_query_key, key, batch.task_query_key]
    assert len(gateway.submit_calls) == 2
