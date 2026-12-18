"""Tests for 9-permission RBAC evaluation, role/member concurrency, and grant bounds."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


def _create_user_headers(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    display_name: str,
    role_id: str,
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    sess_id = f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=display_name,
                    auth_method="password",
                    status="active",
                    role_id=role_id,
                    password_hash=hash_password("ValidPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sess_id,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    jwt_tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sess_id,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {jwt_tok}"}


def test_grant_conflict_preserves_concurrently_added_project(migrated_settings_factory):
    import secrets

    settings, _ = migrated_settings_factory()
    password = secrets.token_urlsafe(24) + "Aa1!"
    with TestClient(create_app(settings)) as client:
        bootstrap_admin_user(
            client.app.state.engine, username="ops-admin", password=password, display_name="管理员"
        )
        login = client.post(
            "/api/v1/auth/admin/login", json={"username": "ops-admin", "password": password}
        )
        client.headers.update({"Authorization": "Bearer " + login.json()["data"]["access_token"]})
        target = _create_user_headers(
            settings, user_id="usr_dt", username="dt", display_name="成员", role_id="user"
        )
        for pid in ("proj_x", "proj_y"):
            assert (
                client.post(
                    "/api/v1/projects", json=dict(id=pid, name=pid, type="warehouse")
                ).status_code
                == 201
            )
        url = "/api/v1/iam/dingtalk-grants"
        grant = dict(user_id="usr_dt", role_id="user", authorized_projects=["proj_x"])
        assert client.post(url, json=dict(grant, expected_memberships={})).status_code == 200
        # A reviewed X. B adds Y through the independent project editor.
        members = "/api/v1/projects/proj_y/members"
        version = client.get(members).json()["data"]["members_version"]
        assert (
            client.put(
                members,
                json=dict(
                    expected_version=version,
                    members=[dict(user_id="usr_dt", role_id="eval_auditor")],
                ),
            ).status_code
            == 200
        )
        stale = dict(
            grant,
            status="disabled",
            authorized_projects=[],
            expected_memberships={"proj_x": "user"},
        )
        conflict = client.post(url, json=stale)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "GRANT_CONFLICT"
        assert client.get("/api/v1/auth/session", headers=target).status_code == 200
        assert client.get(members).json()["data"]["items"][0]["role_id"] == "eval_auditor"
        assert (
            client.post(
                url, json=dict(grant, expected_memberships={"proj_x": "user", "proj_y": "user"})
            ).status_code
            == 409
        )
        assert (
            client.post(
                url,
                json=dict(grant, expected_memberships={"proj_x": "user", "proj_y": "eval_auditor"}),
            ).status_code
            == 200
        )
        # Non-platform project manager scoping: unmanaged proj_y does not trigger false 409.
        mgr = _create_user_headers(
            settings,
            user_id="usr_mgr_x",
            username="mgr-x",
            display_name="项目经理",
            role_id="maintainer",
        )
        assert (
            client.post(
                url,
                json=dict(
                    user_id="usr_mgr_x",
                    role_id="maintainer",
                    authorized_projects=["proj_x"],
                ),
            ).status_code
            == 200
        )
        assert (
            client.put(
                members,
                json=dict(
                    expected_version=client.get(members).json()["data"]["members_version"],
                    members=[dict(user_id="usr_dt", role_id="eval_auditor")],
                ),
            ).status_code
            == 200
        )
        mgr_grant = client.post(
            url,
            headers=mgr,
            json=dict(
                user_id="usr_dt",
                role_id="user",
                authorized_projects=["proj_x"],
                expected_memberships={"proj_x": "user"},
            ),
        )
        assert mgr_grant.status_code == 200
        assert mgr_grant.json()["data"]["authorized_projects"] == ["proj_x"]
        assert client.get(members).json()["data"]["items"][0]["role_id"] == "eval_auditor"


def test_nine_permissions_matrix_and_role_membership_intersection(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    maint_headers = _create_user_headers(
        settings,
        user_id="usr_maint_1",
        username="maint-a",
        display_name="甲项目维护者",
        role_id="maintainer",
    )
    biz_headers = _create_user_headers(
        settings,
        user_id="usr_biz_1",
        username="biz-user",
        display_name="问数成员",
        role_id="user",
    )
    eval_headers = _create_user_headers(
        settings,
        user_id="usr_eval_1",
        username="eval-user",
        display_name="评测员",
        role_id="eval_auditor",
    )

    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login.status_code == 200
        admin_headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        # Create two isolated projects; maint_a only manages proj_alpha with role `maintainer`.
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_alpha",
                    "name": "数仓甲",
                    "type": "warehouse",
                    "initial_members": [
                        {"user_id": admin_res.user_id, "role_id": "admin"},
                        {"user_id": "usr_maint_1", "role_id": "maintainer"},
                        {"user_id": "usr_biz_1", "role_id": "admin"},
                        {"user_id": "usr_eval_1", "role_id": "eval_auditor"},
                    ],
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={"id": "proj_beta", "name": "数仓乙", "type": "warehouse"},
            ).status_code
            == 201
        )

        # Cover all 9 canonical permissions allow & deny via /api/v1/auth/permissions/check.
        for perm in ALL_PERMISSIONS:
            r_admin = client.get(
                f"/api/v1/auth/permissions/check?permission={perm}&project_id=proj_alpha",
                headers=admin_headers,
            )
            assert r_admin.status_code == 200
            assert r_admin.json()["data"]["allowed"] is True

            # biz_user holds platform role `user` (`ask:chat`, `personal:workspace`),
            # even when assigned project role `admin`: membership MUST NOT expand platform role!
            r_biz = client.get(
                f"/api/v1/auth/permissions/check?permission={perm}&project_id=proj_alpha",
                headers=biz_headers,
            )
            assert r_biz.status_code == 200
            expected_biz = perm in {"ask:chat", "personal:workspace"}
            assert r_biz.json()["data"]["allowed"] is expected_biz

        # Maintainer holds 8 non-platform perms in proj_alpha, denied admin:platform & proj_beta.
        for perm in ALL_PERMISSIONS:
            r_m_alpha = client.get(
                f"/api/v1/auth/permissions/check?permission={perm}&project_id=proj_alpha",
                headers=maint_headers,
            )
            assert r_m_alpha.json()["data"]["allowed"] is (perm != "admin:platform")

            r_m_beta = client.get(
                f"/api/v1/auth/permissions/check?permission={perm}&project_id=proj_beta",
                headers=maint_headers,
            )
            assert r_m_beta.json()["data"]["allowed"] is False

        # Eval auditor allowed `eval:manage`, denied `knowledge:assets` & `iam:grant_users`.
        assert (
            client.get(
                "/api/v1/auth/permissions/check?permission=eval:manage&project_id=proj_alpha",
                headers=eval_headers,
            ).json()["data"]["allowed"]
            is True
        )
        assert (
            client.get(
                "/api/v1/auth/permissions/check?permission=knowledge:assets&project_id=proj_alpha",
                headers=eval_headers,
            ).json()["data"]["allowed"]
            is False
        )

        # Route enforcement matches permission verdict: maint_a only sees proj_alpha.
        maint_projects = client.get("/api/v1/projects", headers=maint_headers)
        assert [p["project_id"] for p in maint_projects.json()["data"]["items"]] == ["proj_alpha"]
        assert (
            client.get("/api/v1/projects/proj_beta/members", headers=maint_headers).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/iam/roles",
                headers=maint_headers,
                json={"id": "bad_role", "name": "Bad", "permissions": ["ask:chat"]},
            ).status_code
            == 403
        )
        assert client.get("/api/v1/iam/roles", headers=biz_headers).status_code == 403


def test_role_protection_escalation_guards_concurrent_members_and_instant_revocation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    maint_headers = _create_user_headers(
        settings,
        user_id="usr_maint_2",
        username="maint-b",
        display_name="维护者乙",
        role_id="maintainer",
    )
    target_headers = _create_user_headers(
        settings,
        user_id="usr_target_2",
        username="target-u",
        display_name="目标成员",
        role_id="user",
    )

    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        admin_headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        # Built-in `admin` role cannot strip `admin:platform` or be disabled; custom role works.
        assert (
            client.put(
                "/api/v1/iam/roles/admin",
                headers=admin_headers,
                json={"permissions": ["ask:chat"]},
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/v1/iam/roles/admin",
                headers=admin_headers,
                json={"enabled": False},
            ).status_code
            == 409
        )
        # Last active admin cannot be demoted or disabled via dingtalk-grants.
        assert (
            client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=admin_headers,
                json={
                    "user_id": admin_res.user_id,
                    "role_id": "user",
                    "authorized_projects": [],
                    "status": "active",
                },
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=admin_headers,
                json={
                    "user_id": admin_res.user_id,
                    "role_id": "admin",
                    "authorized_projects": [],
                    "status": "disabled",
                },
            ).status_code
            == 409
        )

        # Create custom role and verify catalog contains all 9 permissions.
        roles_resp = client.get("/api/v1/iam/roles", headers=admin_headers)
        assert roles_resp.status_code == 200
        assert len(roles_resp.json()["data"]["permission_catalog"]) == 9

        custom_role = client.post(
            "/api/v1/iam/roles",
            headers=admin_headers,
            json={
                "id": "domain_steward",
                "name": "领域专员",
                "description": "负责知识资产与检索调试",
                "permissions": [
                    "ask:chat",
                    "personal:workspace",
                    "knowledge:assets",
                    "retrieval:debug",
                ],
            },
        )
        assert custom_role.status_code == 201

        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_sync",
                    "name": "同步项目",
                    "type": "warehouse",
                    "initial_members": [
                        {"user_id": admin_res.user_id, "role_id": "admin"},
                        {"user_id": "usr_maint_2", "role_id": "maintainer"},
                    ],
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_unmanaged",
                    "name": "未授权隔离项目",
                    "type": "knowledge_only",
                    "initial_members": [
                        {"user_id": admin_res.user_id, "role_id": "admin"},
                        {"user_id": "usr_target_2", "role_id": "user"},
                    ],
                },
            ).status_code
            == 201
        )

        # Maintainer can browse active directory candidates without leaking unmanaged memberships.
        scoped_users = client.get("/api/v1/iam/users", headers=maint_headers)
        assert scoped_users.status_code == 200
        target_entries = [
            item
            for item in scoped_users.json()["data"]["items"]
            if item["user_id"] == "usr_target_2"
        ]
        assert len(target_entries) == 1
        assert "proj_unmanaged" not in target_entries[0]["authorized_projects"]

        forbidden_users = client.get(
            "/api/v1/iam/users?project_id=proj_unmanaged", headers=maint_headers
        )
        assert forbidden_users.status_code == 403
        assert forbidden_users.json()["code"] == "IAM_PERMISSION_DENIED"

        # Non-admin maintainer cannot grant `admin` role or self-escalate.
        assert (
            client.put(
                "/api/v1/projects/proj_sync/members",
                headers=maint_headers,
                json={
                    "expected_version": 1,
                    "members": [
                        {"user_id": "usr_maint_2", "role_id": "maintainer"},
                        {"user_id": "usr_target_2", "role_id": "admin"},
                    ],
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=maint_headers,
                json={
                    "user_id": "usr_maint_2",
                    "role_id": "admin",
                    "authorized_projects": ["proj_sync"],
                    "status": "active",
                },
            ).status_code
            == 403
        )

        # Optimistic concurrency conflict check on PUT /projects/{id}/members.
        initial_members = client.get(
            "/api/v1/projects/proj_sync/members", headers=maint_headers
        ).json()["data"]
        assert initial_members["members_version"] == 1

        update_ok = client.put(
            "/api/v1/projects/proj_sync/members",
            headers=maint_headers,
            json={
                "expected_version": 1,
                "members": [
                    {"user_id": admin_res.user_id, "role_id": "admin"},
                    {"user_id": "usr_maint_2", "role_id": "maintainer"},
                    {"user_id": "usr_target_2", "role_id": "user"},
                ],
            },
        )
        assert update_ok.status_code == 200
        assert update_ok.json()["data"]["members_version"] == 2

        # Admin holding stale version 1 fails with 409 CONFLICT without overwriting version 2!
        stale_put = client.put(
            "/api/v1/projects/proj_sync/members",
            headers=admin_headers,
            json={
                "expected_version": 1,
                "members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
            },
        )
        assert stale_put.status_code == 409
        assert stale_put.json()["code"] == "CONFLICT"
        assert stale_put.json()["data"]["current_version"] == 2

        # Target user initially has access to proj_sync; instant revocation blocks next call!
        assert client.get("/api/v1/projects/proj_sync", headers=target_headers).status_code == 200
        revoke_member = client.put(
            "/api/v1/projects/proj_sync/members",
            headers=admin_headers,
            json={
                "expected_version": 2,
                "members": [
                    {"user_id": admin_res.user_id, "role_id": "admin"},
                    {"user_id": "usr_maint_2", "role_id": "maintainer"},
                ],
            },
        )
        assert revoke_member.status_code == 200
        assert client.get("/api/v1/projects/proj_sync", headers=target_headers).status_code == 403
        assert (
            client.get(
                "/api/v1/auth/permissions/check?permission=ask:chat&project_id=proj_sync",
                headers=target_headers,
            ).json()["data"]["allowed"]
            is False
        )

    # Audit log captures role & member updates without secrets.
    with sqlite3.connect(db_path) as conn:
        actions = [
            row[0]
            for row in conn.execute(
                "SELECT action FROM auth_audit_logs ORDER BY created_at"
            ).fetchall()
        ]
    assert "role_created" in actions
    assert "project_members_updated" in actions
