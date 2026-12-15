"""Exercise the periodic DTB entry point against migrated storage and the fake gateway."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_dtb_pull import PROJECT_PULL_SECRET, TEST_KEK, FakeDtbGatewayClient
from test_zone_c_git_commit import _bootstrap_admin_headers, _create_project

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.scheduler import latest_due_slot, run_due_pulls
from semantica_agent.modules.warehouse.usecases import TriggerDtbPullInput, trigger_dtb_pull

SLOT = datetime(2026, 12, 15, 18, tzinfo=UTC)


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
            return run_due_pulls(app.state.engine, settings, gateway, now=now)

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
        assert cfg.last_scheduled_at.replace(tzinfo=UTC) == SLOT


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


def test_resume_crashed_download_from_query_key(schedule):
    tick, sessions, gateway, _ = schedule
    gateway.mode = "poll_pending"
    tick(SLOT)
    with sessions.begin() as session:
        batch = session.scalars(select(DtbPullBatch)).one()
        batch.status = "downloading"
        batch.current_stage = "download_tables"
        batch.execution_id = "crashed"
        batch.execution_until = SLOT + timedelta(seconds=45)
    gateway.mode = "ok"
    tick(SLOT + timedelta(minutes=1))
    with sessions() as session:
        assert session.scalars(select(DtbPullBatch)).one().status == "succeeded"
    assert len(gateway.submit_calls) == 2
