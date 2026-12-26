"""Tests for project-scoped MCP Service Account issuance, revocation, and verification."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from identity_helpers import login_admin, seed_admin
from identity_helpers import seed_user_headers as _seed_user

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.workspace.service_accounts import verify_mcp_service_account_token

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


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
    seed_admin(settings)

    with TestClient(create_app(settings)) as client:
        admin_h = login_admin(client)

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
        def issue(headers, suffix, *, scope, project_id="proj_dw_a", expires_days=30):
            return client.post(
                "/api/v1/me/service-accounts",
                headers=headers,
                json={
                    "project_id": project_id,
                    "name_suffix": suffix,
                    "scope": scope,
                    "expires_days": expires_days,
                },
            )

        def verify(secret, project_id, **options):
            return client.post(
                "/api/v1/me/service-accounts/verify",
                headers={"Authorization": f"Bearer {secret}"},
                json={"project_id": project_id, **options},
            )

        # User lacks access to proj_dw_b
        no_proj = issue(alice_h, "cli_b", scope="knowledge_read", project_id="proj_dw_b")
        assert no_proj.status_code == 403
        assert no_proj.json()["code"] == "IAM_PERMISSION_DENIED"

        # Standard `user` cannot escalate to `retrieval_debug` or `admin:platform`
        esc_debug = issue(alice_h, "cli_dbg", scope="retrieval_debug")
        assert esc_debug.status_code == 403
        assert esc_debug.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        esc_admin = issue(alice_h, "cli_adm", scope="admin:platform")
        assert esc_admin.status_code == 403
        assert esc_admin.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        # Custom role lacking ask:chat cannot even issue knowledge_read
        charlie_esc = issue(charlie_h, "cli_c", scope="knowledge_read")
        assert charlie_esc.status_code == 403
        assert charlie_esc.json()["code"] == "IAM_PRIVILEGE_ESCALATION_DENIED"

        # knowledge_and_query rejected on knowledge_only project
        kb_query = issue(alice_h, "cli_kbq", scope="knowledge_and_query", project_id="proj_kb")
        assert kb_query.status_code == 422
        assert kb_query.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"

        # knowledge_and_query requires personal DTB Dev Key
        no_dtb = issue(alice_h, "cli_nodtb", scope="knowledge_and_query")
        assert no_dtb.status_code == 412
        assert no_dtb.json()["code"] == "CREDENTIAL_DTB_KEY_MISSING"

        # 2. Issue valid knowledge_read SA for Alice on proj_dw_a
        issued_alice = issue(alice_h, "local_cli", scope="knowledge_read")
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
        dup_issue = issue(alice_h, "local_cli", scope="knowledge_read")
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
        verify_ok = verify(alice_secret, "proj_dw_a", required_scope="knowledge_read")
        assert verify_ok.status_code == 200
        assert verify_ok.json()["data"]["owner_username"] == "alice"
        assert verify_ok.json()["data"]["project_id"] == "proj_dw_a"

        # Cross-project access to proj_dw_b MUST fail
        verify_cross_proj = verify(alice_secret, "proj_dw_b")
        assert verify_cross_proj.status_code == 403
        assert verify_cross_proj.json()["code"] == "MCP_SA_PROJECT_MISMATCH"

        # Scope escalation via verify MUST fail
        verify_higher_scope = verify(
            alice_secret, "proj_dw_a", required_scope="knowledge_and_query"
        )
        assert verify_higher_scope.status_code == 403
        assert verify_higher_scope.json()["code"] == "MCP_SA_SCOPE_INSUFFICIENT"

        # Tampered token rejected
        tampered = alice_secret[:-4] + ("abcd" if not alice_secret.endswith("abcd") else "wxyz")
        verify_tampered = verify(tampered, "proj_dw_a")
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
        verify_revoked = verify(alice_secret, "proj_dw_a")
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
        issued_bob = issue(bob_h, "debug_cli", scope="retrieval_debug", expires_days=90)
        assert issued_bob.status_code == 201
        bob_secret = issued_bob.json()["data"]["client_secret"]

        # Verifying the same account must observe the owner's current status every time.
        for status in ("active", "disabled", "active", "pending", "active"):
            with client.app.state.engine.begin() as db:
                db.exec_driver_sql(
                    "UPDATE iam_users SET status = ? WHERE user_id = 'usr_bob'", (status,)
                )
            response = verify(bob_secret, "proj_dw_a", required_scope="retrieval_debug")
            if status == "active":
                assert response.status_code == 200
            else:
                assert (
                    response.status_code == 403
                    and response.json()["code"] == "MCP_SA_OWNER_INACTIVE"
                )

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

        verify_bob_downgraded = verify(bob_secret, "proj_dw_a")
        assert verify_bob_downgraded.status_code == 403
        assert verify_bob_downgraded.json()["code"] == "MCP_SA_PERMISSION_DOWNGRADED"

        # Bind DTB Dev Key for Alice -> issue `knowledge_and_query` -> verify -> unbind -> 412
        bind_dtb = client.put(
            "/api/v1/me/credentials/dtb-dev-key",
            headers=alice_h,
            json={"dev_key": "dtb-dev-alice-secret-value-01"},
        )
        assert bind_dtb.status_code == 200

        issued_query_sa = issue(alice_h, "query_cli", scope="knowledge_and_query", expires_days=60)
        assert issued_query_sa.status_code == 201
        query_secret = issued_query_sa.json()["data"]["client_secret"]

        verify_query_ok = verify(query_secret, "proj_dw_a")
        assert verify_query_ok.status_code == 200

        unbind_dtb = client.delete("/api/v1/me/credentials/dtb-dev-key", headers=alice_h)
        assert unbind_dtb.status_code == 200

        verify_query_after_unbind = verify(query_secret, "proj_dw_a")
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

        verify_alice_removed = verify(query_secret, "proj_dw_a", required_scope="knowledge_read")
        assert verify_alice_removed.status_code == 403
        assert verify_alice_removed.json()["code"] == "MCP_SA_PERMISSION_DOWNGRADED"

        # Archive proj_dw_a -> Bob's active SA is rejected with MCP_SA_PROJECT_INACTIVE
        bob_kr = issue(bob_h, "bob_read", scope="knowledge_read")
        assert bob_kr.status_code == 201
        bob_kr_secret = bob_kr.json()["data"]["client_secret"]

        archive_a = client.patch(
            "/api/v1/projects/proj_dw_a",
            headers=admin_h,
            json={"status": "archived"},
        )
        assert archive_a.status_code == 200

        verify_archived = verify(bob_kr_secret, "proj_dw_a")
        assert verify_archived.status_code == 403
        assert verify_archived.json()["code"] == "MCP_SA_PROJECT_INACTIVE"

        issue_on_archived = issue(bob_h, "fail_arch", scope="knowledge_read")
        assert issue_on_archived.status_code == 409
        assert issue_on_archived.json()["code"] == "PROJECT_ARCHIVED"
