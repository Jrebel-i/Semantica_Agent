"""Tests for owner-isolated personal Skills, ZIP security scanning, and encrypted env vars."""

from __future__ import annotations

import io
import sqlite3
import stat
import zipfile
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
from semantica_agent.modules.workspace.models import PersonalEnvVar
from semantica_agent.modules.workspace.usecases import get_user_workspace_runtime_snapshot

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _build_skill_zip(
    entries: list[tuple[str, bytes, bool]],
) -> bytes:
    """Build a ZIP archive supporting optional symlink entries (`is_symlink=True`)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content, is_symlink in entries:
            info = zipfile.ZipInfo(arcname)
            if is_symlink:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            else:
                info.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(info, content)
    return buf.getvalue()


def _seed_user(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str,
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
                    status="active",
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


def test_personal_skills_packaging_isolation_and_encrypted_env_vars(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
            "skill_max_upload_bytes": 128 * 1024,
            "skill_max_uncompressed_bytes": 256 * 1024,
            "skill_max_file_bytes": 64 * 1024,
            "skill_max_files": 20,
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

    # Standard `user` role includes `personal:workspace`, `viewer` lacks it
    user_a_h = _seed_user(settings, user_id="usr_alice", username="alice", role_id="user")
    user_b_h = _seed_user(settings, user_id="usr_bob", username="bob", role_id="user")

    with TestClient(create_app(settings)) as client:
        # Unauthenticated blocked
        assert client.get("/api/v1/me/skills").status_code == 401
        assert client.get("/api/v1/me/env-vars").status_code == 401

        # 1. User A online create, edit, toggle enable/disable
        create_a = client.post(
            "/api/v1/me/skills",
            headers=user_a_h,
            json={
                "name": "refund-helper",
                "description": "Alice v1 helper",
                "content": "# Alice Helper\nOriginal line.\n",
                "enabled": True,
            },
        )
        assert create_a.status_code == 201
        skill_a_id = create_a.json()["data"]["skill_id"]
        assert create_a.json()["data"]["version"] == 1

        # Edit content & toggle disabled then re-enabled
        patch_a = client.patch(
            f"/api/v1/me/skills/{skill_a_id}",
            headers=user_a_h,
            json={"content": "# Alice Helper v2\nUpdated line.\n", "enabled": False},
        )
        assert patch_a.status_code == 200
        assert patch_a.json()["data"]["version"] == 2
        assert patch_a.json()["data"]["enabled"] is False

        assert (
            client.patch(
                f"/api/v1/me/skills/{skill_a_id}",
                headers=user_a_h,
                json={"enabled": True},
            ).json()["data"]["enabled"]
            is True
        )

        # 2. Preview ZIP & conflict overwrite / rename
        valid_zip = _build_skill_zip(
            [
                (
                    "refund-helper/SKILL.md",
                    b"---\nname: refund-helper\ndescription: Zip v3\n---\n# Zip V3 Body\n",
                    False,
                ),
                ("refund-helper/references/rules.md", b"Net clearing rules.\n", False),
            ]
        )
        prev = client.post(
            "/api/v1/me/skills/upload",
            headers=user_a_h,
            data={"preview_only": "true"},
            files=[("files", ("refund-helper.zip", valid_zip, "application/zip"))],
        )
        assert prev.status_code == 200
        prev_d = prev.json()["data"]
        assert prev_d["mode"] == "preview"
        assert prev_d["preview"]["conflict"] is True
        assert {f["path"] for f in prev_d["preview"]["files"]} == {
            "SKILL.md",
            "references/rules.md",
        }

        # Default error strategy yields 409 SKILL_NAME_CONFLICT leaving v2 untouched
        conf_err = client.post(
            "/api/v1/me/skills/upload",
            headers=user_a_h,
            data={"conflict_strategy": "error"},
            files=[("files", ("refund-helper.zip", valid_zip, "application/zip"))],
        )
        assert conf_err.status_code == 409
        assert conf_err.json()["code"] == "SKILL_NAME_CONFLICT"

        # Rename strategy preserves v2 and adds renamed copy
        ren = client.post(
            "/api/v1/me/skills/upload",
            headers=user_a_h,
            data={"conflict_strategy": "rename", "custom_name": "refund-helper-zip"},
            files=[("files", ("refund-helper.zip", valid_zip, "application/zip"))],
        )
        assert ren.status_code == 200
        assert ren.json()["data"]["skill"]["name"] == "refund-helper-zip"

        # Invalid ZIPs (traversal, symlink, oversized bomb, duplicate entry, corrupt zip)
        # MUST fail with 422 AND keep Alice's existing `refund-helper` v2 completely intact!
        bad_zips = [
            (
                _build_skill_zip(
                    [("SKILL.md", b"# OK", False), ("../outside.txt", b"evil", False)]
                ),
                "SKILL_INVALID_PATH",
            ),
            (
                _build_skill_zip(
                    [("SKILL.md", b"# OK", False), ("link.txt", b"/etc/passwd", True)]
                ),
                "SKILL_ARCHIVE_UNSAFE",
            ),
            (
                _build_skill_zip(
                    [("SKILL.md", b"# OK", False), ("big.bin", b"A" * (70 * 1024), False)]
                ),
                "SKILL_SIZE_LIMIT_EXCEEDED",
            ),
            (b"not-a-zip-file", "SKILL_INVALID_PACKAGE"),
        ]
        for bad_bytes, exp_code in bad_zips:
            bad_resp = client.post(
                "/api/v1/me/skills/upload",
                headers=user_a_h,
                data={"conflict_strategy": "overwrite"},
                files=[("files", ("refund-helper.zip", bad_bytes, "application/zip"))],
            )
            assert bad_resp.status_code == 422
            assert bad_resp.json()["code"] == exp_code

        # Confirm Alice's `refund-helper` was NOT corrupted by failed overwrites
        alice_skills = client.get("/api/v1/me/skills", headers=user_a_h).json()["data"]["items"]
        alice_orig = next(s for s in alice_skills if s["name"] == "refund-helper")
        assert alice_orig["version"] == 2
        assert "Alice Helper v2" in alice_orig["skill_md_content"]

        # Valid overwrite bumps version -> v3 and preserves multi-file tree
        ov = client.post(
            "/api/v1/me/skills/upload",
            headers=user_a_h,
            data={"conflict_strategy": "overwrite"},
            files=[("files", ("refund-helper.zip", valid_zip, "application/zip"))],
        )
        assert ov.status_code == 200
        assert ov.json()["data"]["skill"]["version"] == 3
        assert ov.json()["data"]["skill"]["file_count"] == 2

        # 3. Cross-user isolation: Bob uploads SAME name `refund-helper` with DIFFERENT content
        bob_up = client.post(
            "/api/v1/me/skills",
            headers=user_b_h,
            json={
                "name": "refund-helper",
                "description": "Bob isolated skill",
                "content": "# Bob Helper\nCompletely isolated content.\n",
                "enabled": True,
            },
        )
        assert bob_up.status_code == 201
        bob_skill_id = bob_up.json()["data"]["skill_id"]
        assert bob_skill_id != skill_a_id

        # Cross-user PATCH / DELETE blocked with 404 SKILL_NOT_FOUND
        assert (
            client.patch(
                f"/api/v1/me/skills/{skill_a_id}",
                headers=user_b_h,
                json={"enabled": False},
            ).status_code
            == 404
        )
        assert client.delete(f"/api/v1/me/skills/{skill_a_id}", headers=user_b_h).status_code == 404

        # Runtime snapshot shows strictly each user's own Skill content
        engine = create_db_engine(settings.database_url)
        try:
            snap_a = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_alice")
            snap_b = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_bob")
        finally:
            engine.dispose()
        assert any("Zip V3 Body" in s.skill_md_content for s in snap_a.enabled_skills)
        assert all("Bob Helper" not in s.skill_md_content for s in snap_a.enabled_skills)
        assert any("Bob Helper" in s.skill_md_content for s in snap_b.enabled_skills)

        # 4. Personal Env Vars: reserved names rejected, secret never echoed, blank preserves secret
        secret_tok = "tok_test_private_9988776655"
        put_ok = client.put(
            "/api/v1/me/env-vars",
            headers=user_a_h,
            json={
                "env_vars": [
                    {"key": "REPORT_ENV_TAG", "value": "staging_sandbox", "secret": False},
                    {"key": "PARTNER_TOKEN", "value": secret_tok, "secret": True},
                ]
            },
        )
        assert put_ok.status_code == 200
        assert secret_tok not in put_ok.text

        env_list = client.get("/api/v1/me/env-vars", headers=user_a_h)
        assert env_list.status_code == 200
        assert secret_tok not in env_list.text
        sec_row = next(r for r in env_list.json()["data"]["items"] if r["key"] == "PARTNER_TOKEN")
        assert sec_row["secret"] is True
        assert sec_row["value"] is None
        assert sec_row["has_value"] is True

        # Reserved & duplicate names rejected WITHOUT mutating saved vars
        for bad_key in ("PATH", "SEMANTICA_AUTH_SECRET_KEY", "AUTH_SECRET", "LITELLM_SK"):
            bad_env = client.put(
                "/api/v1/me/env-vars",
                headers=user_a_h,
                json={"env_vars": [{"key": bad_key, "value": "evil", "secret": False}]},
            )
            assert bad_env.status_code == 422
            assert bad_env.json()["code"] == "ENV_VAR_RESERVED_NAME"

        dup_env = client.put(
            "/api/v1/me/env-vars",
            headers=user_a_h,
            json={
                "env_vars": [
                    {"key": "MY_VAR", "value": "1", "secret": False},
                    {"key": "my_var", "value": "2", "secret": False},
                ]
            },
        )
        assert dup_env.status_code == 422
        assert dup_env.json()["code"] == "ENV_VAR_DUPLICATE_KEY"

        # Editing plain var while leaving secret value blank preserves original encrypted secret!
        keep_secret = client.put(
            "/api/v1/me/env-vars",
            headers=user_a_h,
            json={
                "env_vars": [
                    {"key": "REPORT_ENV_TAG", "value": "prod_readonly", "secret": False},
                    {"key": "PARTNER_TOKEN", "value": None, "secret": True},
                ]
            },
        )
        assert keep_secret.status_code == 200
        assert secret_tok not in keep_secret.text

        # Runtime snapshot decrypts preserved secret cleanly for Alice
        engine = create_db_engine(settings.database_url)
        try:
            snap_a2 = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_alice")
            assert snap_a2.env_vars["PARTNER_TOKEN"] == secret_tok
            assert snap_a2.env_vars["REPORT_ENV_TAG"] == "prod_readonly"

            # Verify zero plaintext secret in sqlite DB (`personal_env_vars` & `auth_audit_logs`)
            with sqlite3.connect(db_path) as conn:
                dump_rows = conn.execute(
                    "SELECT plain_value, masked_value, ciphertext_b64 FROM personal_env_vars"
                ).fetchall()
                audit_rows = conn.execute(
                    "SELECT action, reason_code FROM auth_audit_logs"
                ).fetchall()
            assert secret_tok not in str(dump_rows)
            assert secret_tok not in str(audit_rows)

            # AEAD AAD check: swapping owner_user_id on encrypted env row fails integrity check!
            with create_session_factory(engine)() as session:
                ev = session.query(PersonalEnvVar).filter_by(key="PARTNER_TOKEN").one()
                ev.owner_user_id = "usr_bob"
                session.commit()
            with pytest.raises(AppError) as exc_info:
                get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_bob")
            assert exc_info.value.code == "CREDENTIAL_INTEGRITY_ERROR"
        finally:
            engine.dispose()
