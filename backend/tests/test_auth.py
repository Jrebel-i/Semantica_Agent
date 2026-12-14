"""Tests for administrator bootstrap, password login, session verification, and logout."""

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.iam.security import issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


def test_empty_db_has_no_default_admin_login(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        for default_pw in ("admin", "admin123", "admin123456", "password1234"):
            resp = client.post(
                "/api/v1/auth/admin/login",
                json={"username": "admin", "password": default_pw},
            )
            assert resp.status_code == 401
            assert resp.json()["code"] == "AUTH_INVALID_CREDENTIALS"

    with sqlite3.connect(db_path) as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM iam_users").fetchone()[0]
        role_count = conn.execute("SELECT COUNT(*) FROM iam_roles").fetchone()[0]
    assert user_count == 0
    assert role_count == 4


def test_bootstrap_admin_rejects_weak_passwords_and_duplicate_init(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        for weak in ("", "short", "admin123456", "  leading_space_pw  "):
            with pytest.raises(AppError) as exc_info:
                bootstrap_admin_user(engine, username="ops-admin", password=weak)
            assert exc_info.value.status_code == 422

        created = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="StrongPassphrase!2026",
            display_name="Ops Admin",
        )
        assert created.role_id == "admin"
        assert created.action == "initialized"

        with pytest.raises(AppError) as dup_err:
            bootstrap_admin_user(
                engine,
                username="ops-admin",
                password="AnotherStrongPass!2026",
            )
        assert dup_err.value.status_code == 409
        assert dup_err.value.code == "ADMIN_ALREADY_INITIALIZED"
    finally:
        engine.dispose()


def test_admin_login_session_check_and_logout_revocation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员甲",
        )
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        # Unauthenticated session request fails with 401.
        unauth = client.get("/api/v1/auth/session")
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "AUTH_TOKEN_EXPIRED"

        # Login succeeds with JWT.
        login_resp = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login_resp.status_code == 200
        login_data = login_resp.json()["data"]
        token = login_data["access_token"]
        assert login_data["user"]["username"] == "ops-admin"
        assert login_data["user"]["role_id"] == "admin"
        assert "admin:platform" in login_data["user"]["permissions"]

        # Session check succeeds with Bearer token.
        auth_headers = {"Authorization": f"Bearer {token}"}
        sess_resp = client.get("/api/v1/auth/session", headers=auth_headers)
        assert sess_resp.status_code == 200
        assert sess_resp.json()["data"]["session_id"] == login_data["session_id"]
        assert sess_resp.json()["data"]["user"]["display_name"] == "平台管理员甲"

        # Logout revokes the session immediately.
        logout_resp = client.post("/api/v1/auth/logout", headers=auth_headers)
        assert logout_resp.status_code == 200
        assert logout_resp.json()["data"]["revoked"] is True

        # Reusing the logged-out JWT fails everywhere with 401 AUTH_TOKEN_EXPIRED.
        assert client.get("/api/v1/auth/session", headers=auth_headers).status_code == 401
        assert client.post("/api/v1/auth/logout", headers=auth_headers).status_code == 401
        assert client.get("/api/v1/system/events", headers=auth_headers).status_code == 401

    with sqlite3.connect(db_path) as conn:
        revoked = conn.execute(
            "SELECT revoke_reason FROM auth_sessions WHERE session_id = ?",
            (login_data["session_id"],),
        ).fetchone()
    assert revoked == ("user_logout",)


def test_forged_expired_and_disabled_role_tokens_rejected(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        boot = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
        )
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        login_resp = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        token = login_resp.json()["data"]["access_token"]
        session_id = login_resp.json()["data"]["session_id"]

        # 1. Tampered JWT signature.
        tampered = token[:-4] + ("AAAA" if token[-4:] != "AAAA" else "BBBB")
        assert (
            client.get(
                "/api/v1/auth/session", headers={"Authorization": f"Bearer {tampered}"}
            ).status_code
            == 401
        )

        # 2. Expired JWT claim.
        expired_jwt = issue_session_jwt(
            secret=settings.auth_secret_key,
            user_id=boot.user_id,
            session_id=session_id,
            issued_at=datetime.now(UTC) - timedelta(hours=2),
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        assert (
            client.get(
                "/api/v1/auth/session", headers={"Authorization": f"Bearer {expired_jwt}"}
            ).status_code
            == 401
        )

        # 3. Disabled role denies session and login.
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE iam_roles SET enabled = 0 WHERE role_id = 'admin'")
            conn.commit()
        disabled_sess = client.get(
            "/api/v1/auth/session", headers={"Authorization": f"Bearer {token}"}
        )
        assert disabled_sess.status_code == 403
        assert disabled_sess.json()["code"] == "IAM_PERMISSION_DENIED"

        # 4. Pending user status returns 403 IAM_USER_PENDING_GRANT.
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE iam_roles SET enabled = 1 WHERE role_id = 'admin'")
            conn.execute(
                "UPDATE iam_users SET status = 'pending' WHERE user_id = ?",
                (boot.user_id,),
            )
            conn.commit()
        pending_login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert pending_login.status_code == 403
        assert pending_login.json()["code"] == "IAM_USER_PENDING_GRANT"


def test_logs_and_audit_never_contain_password_or_raw_jwt(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_pw = "UltraSecretAdminPass!2026"
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        bootstrap_admin_user(engine, username="ops-admin", password=secret_pw)
    finally:
        engine.dispose()

    with caplog.at_level(logging.INFO, logger="semantica_agent"):
        with TestClient(create_app(settings)) as client:
            client.post(
                "/api/v1/auth/admin/login",
                json={"username": "ops-admin", "password": "WrongPassword!999"},
            )
            ok = client.post(
                "/api/v1/auth/admin/login",
                json={"username": "ops-admin", "password": secret_pw},
            )
            token = ok.json()["data"]["access_token"]
            client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})

    log_blob = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_pw not in log_blob
    assert "WrongPassword!999" not in log_blob
    assert token not in log_blob

    with sqlite3.connect(db_path) as conn:
        audit_rows = conn.execute(
            "SELECT action, actor_username, outcome, reason_code, request_id FROM auth_audit_logs"
        ).fetchall()
    audit_blob = repr(audit_rows)
    assert len(audit_rows) >= 4
    assert secret_pw not in audit_blob
    assert "WrongPassword!999" not in audit_blob
    assert token not in audit_blob
