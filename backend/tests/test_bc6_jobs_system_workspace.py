"""Regression tests for Wave BC6: jobs NB1/NB2, system readiness 503 OpenAPI, and SA pagination."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from identity_helpers import login_admin, seed_admin
from identity_helpers import seed_user_headers as _seed_user
from sqlalchemy import event, select, update

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.envelope import as_utc
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.jobs import business
from semantica_agent.modules.jobs.models import BackgroundJob as Job
from semantica_agent.modules.jobs.usecases import scan_and_recover_jobs

START = datetime(2026, 1, 1, tzinfo=UTC)
LATER = START + timedelta(days=7)


def _seed_unready_pending_jobs(engine, count: int) -> None:
    with create_session_factory(engine).begin() as session:
        session.add_all(
            [
                Job(
                    job_id=f"job_unready_{i:04d}",
                    project_id="air-dw",
                    kind="zone_a.migrate",
                    dedupe_key=f"unready-{i}",
                    state="pending_dispatch",
                    attempt=0,
                    max_attempts=3,
                    idempotent=True,
                    user_id="system",
                    input_version="v1",
                    payload_json="{}",
                    created_at=START,
                    updated_at=START,
                )
                for i in range(count)
            ]
        )


def test_pending_rotation_generation_guard_preserves_mid_scan_requeued_row(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    monkeypatch,
) -> None:
    """NB1: rotating unready pending rows must not overwrite newer attempt/updated_at backward."""
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        _seed_unready_pending_jobs(engine, 2005)
        requeued_ts = LATER + timedelta(seconds=10)
        refreshed_ts = LATER + timedelta(seconds=20)
        mutated = False

        def check_ready(eng, row, cfg):
            nonlocal mutated
            if not mutated and row.job_id == "job_unready_0000":
                mutated = True
                # Simulate a worker claiming & retryably failing job_unready_0000 mid-scan,
                # and another writer bumping job_unready_0001's updated_at mid-scan.
                with eng.begin() as conn:
                    conn.execute(
                        update(Job)
                        .where(Job.job_id == "job_unready_0000")
                        .values(attempt=1, state="pending_dispatch", updated_at=requeued_ts)
                    )
                    conn.execute(
                        update(Job)
                        .where(Job.job_id == "job_unready_0001")
                        .values(updated_at=refreshed_ts)
                    )
            return False

        monkeypatch.setattr(business, "ready", check_ready)
        sent: list[str] = []
        scan_and_recover_jobs(engine, sent.append, now=LATER, settings=settings)
        assert mutated
        assert sent == []

        with create_session_factory(engine)() as session:
            rows = {
                r.job_id: (r.attempt, as_utc(r.updated_at))
                for r in session.scalars(
                    select(Job).where(
                        Job.job_id.in_(["job_unready_0000", "job_unready_0001", "job_unready_0002"])
                    )
                )
            }
        expected_rotated = LATER + timedelta(milliseconds=1)
        assert rows["job_unready_0000"] == (1, requeued_ts)
        assert rows["job_unready_0001"] == (0, refreshed_ts)
        assert rows["job_unready_0002"] == (0, expected_rotated)
    finally:
        engine.dispose()


@pytest.mark.parametrize("limit", [99, 1])
def test_pending_scan_decouples_page_size_from_budget_and_caps_at_max_scan(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    monkeypatch,
    limit: int,
) -> None:
    """NB2: scan uses bounded 200-row chunks independent of pending_budget and caps at max_scan."""
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        _seed_unready_pending_jobs(engine, 2100)
        ready_calls = 0

        def count_ready(eng, row, cfg):
            nonlocal ready_calls
            ready_calls += 1
            return False

        monkeypatch.setattr(business, "ready", count_ready)

        selects: list[str] = []

        def record_select(conn, cursor, statement, params, context, many):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        event.listen(engine, "before_cursor_execute", record_select)
        try:
            scan_and_recover_jobs(engine, lambda _: None, now=LATER, settings=settings, limit=limit)
        finally:
            event.remove(engine, "before_cursor_execute", record_select)

        assert ready_calls == 2000
        # 1 expired/stale query + 10 pending pages of 200 rows = 11 SELECTs (not 21 or 2001).
        assert len(selects) <= 12
    finally:
        engine.dispose()


def test_readiness_routes_document_503_in_openapi(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """P2-15: /readyz and /api/v1/system/readiness declare 503 ApiEnvelope[ReadinessData] schema."""
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        schema = client.app.openapi()

    for path in ("/readyz", "/api/v1/system/readiness"):
        responses = schema["paths"][path]["get"]["responses"]
        assert "200" in responses
        assert "503" in responses
        ref_503 = responses["503"]["content"]["application/json"]["schema"]["$ref"]
        assert ref_503 == "#/components/schemas/ApiEnvelope_ReadinessData_"


def test_service_accounts_pagination_validation_and_total_pages(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """P2-14: GET /api/v1/me/service-accounts validates page/page_size and reports total_pages."""
    settings, _ = migrated_settings_factory()
    seed_admin(settings)

    with TestClient(create_app(settings)) as client:
        admin_h = login_admin(client)
        alice_h = _seed_user(settings, user_id="usr_alice", username="alice", role_id="user")
        proj = client.post(
            "/api/v1/projects",
            headers=admin_h,
            json={
                "id": "proj_sa_pg",
                "name": "分页项目",
                "type": "knowledge_only",
                "initial_members": [{"user_id": "usr_alice", "role_id": "user"}],
            },
        )
        assert proj.status_code == 201

        empty = client.get("/api/v1/me/service-accounts", headers=alice_h)
        assert empty.status_code == 200
        assert empty.json()["data"]["total"] == 0
        assert empty.json()["data"]["total_pages"] == 0

        for idx in range(6):
            created = client.post(
                "/api/v1/me/service-accounts",
                headers=alice_h,
                json={
                    "project_id": "proj_sa_pg",
                    "name_suffix": f"cli_{idx}",
                    "scope": "knowledge_read",
                },
            )
            assert created.status_code == 201

        page1 = client.get(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            params={"page": 1, "page_size": 5},
        )
        assert page1.status_code == 200
        d1 = page1.json()["data"]
        assert (d1["total"], d1["page"], d1["page_size"], d1["total_pages"], len(d1["items"])) == (
            6,
            1,
            5,
            2,
            5,
        )

        page2 = client.get(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            params={"page": 2, "page_size": 5},
        )
        assert page2.status_code == 200
        d2 = page2.json()["data"]
        assert (d2["total"], d2["page"], d2["page_size"], d2["total_pages"], len(d2["items"])) == (
            6,
            2,
            5,
            2,
            1,
        )

        for bad_params in (
            {"page": 0},
            {"page": -1},
            {"page": 2_147_483_648},
            {"page_size": 0},
            {"page_size": 101},
        ):
            bad = client.get("/api/v1/me/service-accounts", headers=alice_h, params=bad_params)
            assert bad.status_code == 422, bad_params
