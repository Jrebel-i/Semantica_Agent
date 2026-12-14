"""Tests for project-scoped MCP Service Account issuance, revocation, and verification."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.workspace.service_accounts import verify_mcp_service_account_token

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _seed_user(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str,
    status: str = "active",
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    sid = f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=username,
                    auth_method="password",
                    status=status,
                    role_id=role_id,
                    password_hash=hash_password("MemberPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sid,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_service_account_lifecycle_bounds_and_revocation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
        }
    )
    engine = create_db_engine(settings.database_url)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        admin_login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert admin_login.status_code == 200
        admin_h = {"Authorization": f"Bearer {admin_login.json()['data']['access_token']}"}

        # Seed custom role with personal:workspace ONLY (lacks ask:chat)
        workspace_only_role = client.post(
            "/api/v1/iam/roles",
            headers=admin_h,
            json={
                "id": "workspace_only",
                "name": "仅工作空间",
                "description": "缺少问数权限",
                "permissions": ["personal:workspace"],
            },
        )
        assert workspace_only_role.status_code == 201

        alice_h = _seed_user(settings, user_id="usr_alice", username="alice", role_id="user")
        bob_h = _seed_user(settings, user_id="usr_bob", username="bob", role_id="maintainer")
        charlie_h = _seed_user(
            settings, user_id="usr_charlie", username="charlie", role_id="workspace_only"
        )

        # Provision warehouse proj_dw_a, knowledge_only proj_kb, and warehouse proj_dw_b
        p_a = client.post(
            "/api/v1/projects",
            headers=admin_h,
            json={
                "id": "proj_dw_a",
                "name": "数仓甲",
                "type": "warehouse",
                "default_dialect": "Doris",
                "initial_members": [
                    {"user_id": "usr_alice", "role_id": "user"},
                    {"user_id": "usr_bob", "role_id": "maintainer"},
                    {"user_id": "usr_charlie", "role_id": "workspace_only"},
                ],
            },
        )
        assert p_a.status_code == 201

        p_b = client.post(
            "/api/v1/projects",
            headers=admin_h,
            json={
                "id": "proj_dw_b",
                "name": "数仓乙",
                "type": "warehouse",
                "default_dialect": "Presto",
                "initial_members": [{"user_id": "usr_bob", "role_id": "maintainer"}],
            },
        )
        assert p_b.status_code == 201

        p_kb = client.post(
            "/api/v1/projects",
            headers=admin_h,
            json={
                "id": "proj_kb",
                "name": "纯知识丙",
                "type": "knowledge_only",
                "initial_members": [{"user_id": "usr_alice", "role_id": "user"}],
            },
        )
        assert p_kb.status_code == 201

        # 1. Anti-escalation checks on issuance
        # User lacks access to proj_dw_b
        no_proj = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_b",
                "name_suffix": "cli_b",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert no_proj.status_code == 403
        assert no_proj.json()["code"] == "IAM_PERMISSION_DENIED"

        # Standard `user` cannot escalate to `retrieval_debug` or `admin:platform`
        esc_debug = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "cli_dbg",
                "scope": "retrieval_debug",
                "expires_days": 30,
            },
        )
        assert esc_debug.status_code == 403
        assert esc_debug.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        esc_admin = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "cli_adm",
                "scope": "admin:platform",
                "expires_days": 30,
            },
        )
        assert esc_admin.status_code == 403
        assert esc_admin.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        # Custom role lacking ask:chat cannot even issue knowledge_read
        charlie_esc = client.post(
            "/api/v1/me/service-accounts",
            headers=charlie_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "cli_c",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert charlie_esc.status_code == 403
        assert charlie_esc.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        # knowledge_and_query rejected on knowledge_only project
        kb_query = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_kb",
                "name_suffix": "cli_kbq",
                "scope": "knowledge_and_query",
                "expires_days": 30,
            },
        )
        assert kb_query.status_code == 422
        assert kb_query.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"

        # knowledge_and_query requires personal DTB Dev Key
        no_dtb = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "cli_nodtb",
                "scope": "knowledge_and_query",
                "expires_days": 30,
            },
        )
        assert no_dtb.status_code == 412
        assert no_dtb.json()["code"] == "CREDENTIAL_DTB_KEY_MISSING"

        # 2. Issue valid knowledge_read SA for Alice on proj_dw_a
        issued_alice = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "local_cli",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert issued_alice.status_code == 201
        alice_create_data = issued_alice.json()["data"]
        alice_sa = alice_create_data["service_account"]
        alice_sa_id = alice_sa["sa_id"]
        alice_secret = alice_create_data["client_secret"]
        assert alice_secret.startswith(f"sda_sa_{alice_sa_id}.")
        assert alice_sa["client_id"] == "sa_proj_dw_a_alice_local_cli"
        assert alice_sa["status"] == "active"
        assert "<YOUR_MCP_SA_SECRET>" in alice_create_data["cli_command_template"]
        assert alice_secret not in alice_create_data["cli_command_template"]

        # Duplicate name_suffix triggers 409 conflict
        dup_issue = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "local_cli",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert dup_issue.status_code == 409
        assert dup_issue.json()["code"] == "SA_NAME_CONFLICT"

        # Plaintext MUST NOT exist in DB, audit logs, or GET list
        conn = sqlite3.connect(db_path)
        try:
            sa_row = conn.execute(
                "SELECT client_id, secret_prefix, secret_salt, secret_hash "
                "FROM mcp_service_accounts WHERE sa_id = ?",
                (alice_sa_id,),
            ).fetchone()
            assert sa_row is not None
            assert all(alice_secret not in str(col) for col in sa_row)
            assert sa_row[1].startswith("sda_sa_••••")
            audit_rows = conn.execute(
                "SELECT reason_code, action FROM auth_audit_logs WHERE actor_user_id = ?",
                ("usr_alice",),
            ).fetchall()
            assert any(r[1] == "mcp_sa_created" for r in audit_rows)
            assert all(alice_secret not in str(r) for r in audit_rows)
        finally:
            conn.close()

        list_alice = client.get("/api/v1/me/service-accounts", headers=alice_h)
        assert list_alice.status_code == 200
        list_body = list_alice.json()["data"]
        assert list_body["total"] == 1
        assert list_body["items"][0]["sa_id"] == alice_sa_id
        assert alice_secret not in list_alice.text
        assert "<YOUR_MCP_SA_SECRET>" in list_body["issuable_projects"][0]["cli_command_template"]

        # 3. Verify positive call, cross-project rejection, invalid secret, and expiry
        verify_ok = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {alice_secret}"},
            json={"project_id": "proj_dw_a", "required_scope": "knowledge_read"},
        )
        assert verify_ok.status_code == 200
        assert verify_ok.json()["data"]["owner_username"] == "alice"
        assert verify_ok.json()["data"]["project_id"] == "proj_dw_a"

        # Cross-project access to proj_dw_b MUST fail
        verify_cross_proj = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {alice_secret}"},
            json={"project_id": "proj_dw_b"},
        )
        assert verify_cross_proj.status_code == 403
        assert verify_cross_proj.json()["code"] == "MCP_SA_PROJECT_MISMATCH"

        # Scope escalation via verify MUST fail
        verify_higher_scope = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {alice_secret}"},
            json={"project_id": "proj_dw_a", "required_scope": "knowledge_and_query"},
        )
        assert verify_higher_scope.status_code == 403
        assert verify_higher_scope.json()["code"] == "MCP_SA_SCOPE_INSUFFICIENT"

        # Tampered token rejected
        tampered = alice_secret[:-4] + ("abcd" if not alice_secret.endswith("abcd") else "wxyz")
        verify_tampered = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {tampered}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_tampered.status_code == 401
        assert verify_tampered.json()["code"] == "MCP_SA_INVALID"

        # Simulated future expiry fails immediately
        check_engine = create_db_engine(settings.database_url)
        try:
            with pytest.raises(AppError) as exp_exc:
                verify_mcp_service_account_token(
                    check_engine,
                    project_id="proj_dw_a",
                    bearer_token=alice_secret,
                    now=datetime.now(UTC) + timedelta(days=31),
                )
            assert exp_exc.value.status_code == 401
            assert exp_exc.value.code == "MCP_SA_EXPIRED"
        finally:
            check_engine.dispose()

        # 4. Cross-user isolation & revocation lifecycle
        list_bob = client.get("/api/v1/me/service-accounts", headers=bob_h)
        assert list_bob.status_code == 200
        assert all(row["sa_id"] != alice_sa_id for row in list_bob.json()["data"]["items"])

        bob_revoke_alice = client.delete(
            f"/api/v1/me/service-accounts/{alice_sa_id}",
            headers=bob_h,
        )
        assert bob_revoke_alice.status_code == 404
        assert bob_revoke_alice.json()["code"] == "SA_NOT_FOUND"

        revoke_res = client.delete(
            f"/api/v1/me/service-accounts/{alice_sa_id}",
            headers=alice_h,
        )
        assert revoke_res.status_code == 200
        assert revoke_res.json()["data"]["status"] == "revoked"
        assert revoke_res.json()["data"]["already_revoked"] is False

        # Revoked record stays in GET list with status == "revoked"
        list_after_revoke = client.get("/api/v1/me/service-accounts", headers=alice_h)
        assert list_after_revoke.status_code == 200
        assert list_after_revoke.json()["data"]["items"][0]["status"] == "revoked"

        # New calls with revoked SA are immediately rejected
        verify_revoked = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {alice_secret}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_revoked.status_code == 401
        assert verify_revoked.json()["code"] == "MCP_SA_REVOKED"

        # Idempotent second DELETE returns already_revoked=True
        revoke_again = client.delete(
            f"/api/v1/me/service-accounts/{alice_sa_id}",
            headers=alice_h,
        )
        assert revoke_again.status_code == 200
        assert revoke_again.json()["data"]["already_revoked"] is True

        # 5. Maintainer issues `retrieval_debug` SA, then downgrade / removal / unbind / archive
        issued_bob = client.post(
            "/api/v1/me/service-accounts",
            headers=bob_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "debug_cli",
                "scope": "retrieval_debug",
                "expires_days": 90,
            },
        )
        assert issued_bob.status_code == 201
        bob_secret = issued_bob.json()["data"]["client_secret"]

        verify_bob_ok = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {bob_secret}"},
            json={"project_id": "proj_dw_a", "required_scope": "retrieval_debug"},
        )
        assert verify_bob_ok.status_code == 200

        # Downgrade Bob on proj_dw_a from `maintainer` -> `user` (loses `retrieval:debug`)
        put_members = client.put(
            "/api/v1/projects/proj_dw_a/members",
            headers=admin_h,
            json={
                "expected_version": 1,
                "members": [
                    {"user_id": "usr_alice", "role_id": "user"},
                    {"user_id": "usr_bob", "role_id": "user"},
                ],
            },
        )
        assert put_members.status_code == 200

        verify_bob_downgraded = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {bob_secret}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_bob_downgraded.status_code == 403
        assert verify_bob_downgraded.json()["code"] == "MCP_SA_PERMISSION_DOWNGRADED"

        # Bind DTB Dev Key for Alice -> issue `knowledge_and_query` -> verify -> unbind -> 412
        bind_dtb = client.put(
            "/api/v1/me/credentials/dtb-dev-key",
            headers=alice_h,
            json={"dev_key": "dtb-dev-alice-secret-value-01"},
        )
        assert bind_dtb.status_code == 200

        issued_query_sa = client.post(
            "/api/v1/me/service-accounts",
            headers=alice_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "query_cli",
                "scope": "knowledge_and_query",
                "expires_days": 60,
            },
        )
        assert issued_query_sa.status_code == 201
        query_secret = issued_query_sa.json()["data"]["client_secret"]

        verify_query_ok = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {query_secret}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_query_ok.status_code == 200

        unbind_dtb = client.delete("/api/v1/me/credentials/dtb-dev-key", headers=alice_h)
        assert unbind_dtb.status_code == 200

        verify_query_after_unbind = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {query_secret}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_query_after_unbind.status_code == 412
        assert verify_query_after_unbind.json()["code"] == "CREDENTIAL_DTB_KEY_MISSING"

        # Remove Alice from proj_dw_a -> verify query_sa is now rejected by membership removal
        remove_alice = client.put(
            "/api/v1/projects/proj_dw_a/members",
            headers=admin_h,
            json={
                "expected_version": 2,
                "members": [{"user_id": "usr_bob", "role_id": "user"}],
            },
        )
        assert remove_alice.status_code == 200

        verify_alice_removed = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {query_secret}"},
            json={"project_id": "proj_dw_a", "required_scope": "knowledge_read"},
        )
        assert verify_alice_removed.status_code == 403
        assert verify_alice_removed.json()["code"] == "MCP_SA_PERMISSION_DOWNGRADED"

        # Archive proj_dw_a -> Bob's active SA is rejected with MCP_SA_PROJECT_INACTIVE
        bob_kr = client.post(
            "/api/v1/me/service-accounts",
            headers=bob_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "bob_read",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert bob_kr.status_code == 201
        bob_kr_secret = bob_kr.json()["data"]["client_secret"]

        archive_a = client.patch(
            "/api/v1/projects/proj_dw_a",
            headers=admin_h,
            json={"status": "archived"},
        )
        assert archive_a.status_code == 200

        verify_archived = client.post(
            "/api/v1/me/service-accounts/verify",
            headers={"Authorization": f"Bearer {bob_kr_secret}"},
            json={"project_id": "proj_dw_a"},
        )
        assert verify_archived.status_code == 403
        assert verify_archived.json()["code"] == "MCP_SA_PROJECT_INACTIVE"

        issue_on_archived = client.post(
            "/api/v1/me/service-accounts",
            headers=bob_h,
            json={
                "project_id": "proj_dw_a",
                "name_suffix": "fail_arch",
                "scope": "knowledge_read",
                "expires_days": 30,
            },
        )
        assert issue_on_archived.status_code == 409
        assert issue_on_archived.json()["code"] == "PROJECT_ARCHIVED"
