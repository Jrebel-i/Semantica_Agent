"""Tests for project creation, project isolation, resumable provisioning, and lifecycle gating."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


def _setup_admin_and_member(settings: Settings) -> tuple[dict[str, str], dict[str, str], str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
        member_user_id = "usr_member_only_1"
        member_sess_id = "sess_member_only_1"
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=member_user_id,
                    username="biz-user",
                    display_name="业务成员",
                    auth_method="password",
                    status="active",
                    role_id="user",
                    password_hash=hash_password("MemberPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=member_sess_id,
                    user_id=member_user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now.replace(year=now.year + 1),
                )
            )
            session.commit()

        member_token = issue_session_jwt(
            secret=settings.auth_secret_key,
            user_id=member_user_id,
            session_id=member_sess_id,
            issued_at=now,
            expires_at=now.replace(year=now.year + 1),
        )
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        login_resp = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login_resp.status_code == 200
        admin_token = login_resp.json()["data"]["access_token"]

    return (
        {"Authorization": f"Bearer {admin_token}"},
        {"Authorization": f"Bearer {member_token}"},
        member_user_id,
    )


def test_create_two_project_types_rejects_invalid_and_disallowed_config(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    caplog,
) -> None:
    caplog.set_level(logging.DEBUG)
    settings, db_path = migrated_settings_factory()
    admin_headers, member_headers, member_id = _setup_admin_and_member(settings)
    secret_dtb_token = "dtb-secret-never-log-me-9999"

    with TestClient(create_app(settings)) as client:
        # Strict validation: no silent hyphen/uppercase/whitespace normalization.
        for bad_id in ("air-dw", "AirDw", "1abc", "air dw", "platform", "default"):
            resp = client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={"id": bad_id, "name": "Bad", "type": "warehouse"},
            )
            assert resp.status_code == 422, f"{bad_id} returned {resp.status_code}"
            assert resp.json()["code"] == "PROJECT_INVALID_ID"

        # Knowledge-only project rejects dialect and DTB pull config.
        resp_ko_dialect = client.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={
                "id": "kb_alpha",
                "name": "纯知识甲",
                "type": "knowledge_only",
                "default_dialect": "Doris",
            },
        )
        assert resp_ko_dialect.status_code == 422
        assert resp_ko_dialect.json()["code"] == "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_WAREHOUSE_CONFIG"

        resp_ko_dtb = client.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={
                "id": "kb_alpha",
                "name": "纯知识甲",
                "type": "knowledge_only",
                "dtb_pull_secret": secret_dtb_token,
            },
        )
        assert resp_ko_dtb.status_code == 422
        assert resp_ko_dtb.json()["code"] == "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB"

        # Non-admin user cannot create projects (403).
        resp_forbidden = client.post(
            "/api/v1/projects",
            headers=member_headers,
            json={"id": "dw_alpha", "name": "Denied", "type": "warehouse"},
        )
        assert resp_forbidden.status_code == 403
        assert resp_forbidden.json()["code"] == "IAM_PERMISSION_DENIED"

        # Valid warehouse project creation uses PostgreSQL by default.
        resp_dw = client.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={
                "id": "dw_alpha",
                "name": "数仓项目甲",
                "type": "warehouse",
                "default_dialect": "Presto",
                "git_repo_url": "https://git.example.invalid/semantica/dw-alpha.git",
                "dtb_pull_secret": secret_dtb_token,
                "initial_members": [{"user_id": member_id, "role_id": "user"}],
            },
        )
        assert resp_dw.status_code == 201
        dw = resp_dw.json()["data"]
        assert dw["project_id"] == "dw_alpha"
        assert dw["storage_backend"] == "postgresql"
        assert dw["provision_state"] == {"postgresql": "done"}
        assert {"neo4j_db", "milvus_collection"}.isdisjoint(dw)
        assert dw["default_dialect"] == "Presto"
        assert dw["dtb_pull_configured"] is True
        assert dw["status"] == "active"

        # Valid knowledge-only project succeeds with zero DTB/dialect.
        resp_kb = client.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={
                "id": "kb_gamma",
                "name": "纯知识项目丙",
                "type": "knowledge_only",
            },
        )
        assert resp_kb.status_code == 201
        kb = resp_kb.json()["data"]
        assert kb["storage_backend"] == "postgresql"
        assert kb["provision_state"] == {"postgresql": "done"}
        assert {"neo4j_db", "milvus_collection"}.isdisjoint(kb)
        assert kb["default_dialect"] is None
        assert kb["dtb_pull_configured"] is False

        # Duplicate ID rejected (409).
        resp_dup = client.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={"id": "dw_alpha", "name": "重复", "type": "warehouse"},
        )
        assert resp_dup.status_code == 409
        assert resp_dup.json()["code"] == "PROJECT_ID_CONFLICT"

        # Pure-knowledge project is blocked from warehouse overview (403).
        resp_ko_wh = client.get(
            "/api/v1/projects/kb_gamma/warehouse-overview", headers=admin_headers
        )
        assert resp_ko_wh.status_code == 403
        assert resp_ko_wh.json()["code"] == "PROJECT_WAREHOUSE_FEATURE_DISABLED"

        # Authorized member sees only assigned dw_alpha, not kb_gamma.
        member_list = client.get("/api/v1/projects", headers=member_headers)
        assert member_list.status_code == 200
        assert [p["project_id"] for p in member_list.json()["data"]["items"]] == ["dw_alpha"]
        assert client.get("/api/v1/projects/kb_gamma", headers=member_headers).status_code == 403

    # Verify zero secret leakage in DB or logs.
    assert secret_dtb_token not in caplog.text
    with sqlite3.connect(db_path) as conn:
        raw_dump = repr(conn.execute("SELECT * FROM projects").fetchall()) + repr(
            conn.execute("SELECT * FROM auth_audit_logs").fetchall()
        )
    assert secret_dtb_token not in raw_dump


def test_cross_project_rest_and_job_isolation_and_archive_restore_lifecycle(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    admin_headers, _, _ = _setup_admin_and_member(settings)

    app = create_app(settings)
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_a",
                    "name": "数仓甲",
                    "type": "warehouse",
                    "default_dialect": "Doris",
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_b",
                    "name": "数仓乙",
                    "type": "warehouse",
                    "default_dialect": "Presto",
                },
            ).status_code
            == 201
        )

        # REST events & jobs created inside proj_a cannot be read from proj_b scope.
        ev_a = client.post(
            "/api/v1/system/events",
            headers=admin_headers,
            json={
                "project_id": "proj_a",
                "category": "note",
                "title": "same-name-entity-a",
                "detail": "stored in proj_a only",
            },
        )
        assert ev_a.status_code == 201
        ev_a_id = ev_a.json()["data"]["id"]
        assert (
            client.get(
                f"/api/v1/system/events/{ev_a_id}?project_id=proj_b", headers=admin_headers
            ).status_code
            == 403
        )

        job_a = client.post(
            "/api/v1/system/jobs",
            headers=admin_headers,
            json={
                "project_id": "proj_a",
                "kind": "smoke_build",
                "dedupe_key": "shared_key",
                "payload": {"target": "net_revenue"},
                "dispatch_mode": "inline_smoke",
            },
        )
        assert job_a.status_code == 201
        job_a_id = job_a.json()["data"]["job_id"]
        assert (
            client.get(
                f"/api/v1/system/jobs/{job_a_id}?project_id=proj_b", headers=admin_headers
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/system/jobs/{job_a_id}",
                headers={**admin_headers, "X-Semantica-Project": "proj_b"},
            ).status_code
            == 403
        )

        # Archiving proj_a blocks new writes (events & jobs return 409 PROJECT_ARCHIVED).
        arch_resp = client.patch(
            "/api/v1/projects/proj_a",
            headers=admin_headers,
            json={"status": "archived"},
        )
        assert arch_resp.status_code == 200
        assert arch_resp.json()["data"]["status"] == "archived"

        blocked_ev = client.post(
            "/api/v1/system/events",
            headers=admin_headers,
            json={
                "project_id": "proj_a",
                "category": "note",
                "title": "write-while-archived",
                "detail": "should fail on archived project",
            },
        )
        assert blocked_ev.status_code == 409
        assert blocked_ev.json()["code"] == "PROJECT_ARCHIVED"

        blocked_job = client.post(
            "/api/v1/system/jobs",
            headers=admin_headers,
            json={
                "project_id": "proj_a",
                "kind": "smoke_build",
                "dedupe_key": "k2",
                "payload": {"target": "t"},
            },
        )
        assert blocked_job.status_code == 409
        assert blocked_job.json()["code"] == "PROJECT_ARCHIVED"

        # Restoring the project resumes writes.
        restore_resp = client.patch(
            "/api/v1/projects/proj_a",
            headers=admin_headers,
            json={"status": "active"},
        )
        assert restore_resp.status_code == 200
        assert restore_resp.json()["data"]["status"] == "active"

        resumed_ev = client.post(
            "/api/v1/system/events",
            headers=admin_headers,
            json={
                "project_id": "proj_a",
                "category": "note",
                "title": "write-after-restore",
                "detail": "allowed after restore",
            },
        )
        assert resumed_ev.status_code == 201
