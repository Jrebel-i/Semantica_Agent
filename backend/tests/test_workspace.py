"""Tests for owner-isolated personal Skills, ZIP security scanning, and encrypted env vars."""

from __future__ import annotations

import io
import sqlite3
import stat
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from identity_helpers import seed_admin
from identity_helpers import seed_user_headers as _seed_user

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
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
    seed_admin(settings)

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

        def upload(content=valid_zip, **data):
            return client.post(
                "/api/v1/me/skills/upload",
                headers=user_a_h,
                data=data,
                files=[("files", ("refund-helper.zip", content, "application/zip"))],
            )

        prev = upload(preview_only="true")
        assert prev.status_code == 200
        prev_d = prev.json()["data"]
        assert prev_d["mode"] == "preview"
        assert prev_d["preview"]["conflict"] is True
        assert {f["path"] for f in prev_d["preview"]["files"]} == {
            "SKILL.md",
            "references/rules.md",
        }

        # Default error strategy yields 409 SKILL_NAME_CONFLICT leaving v2 untouched
        conf_err = upload(conflict_strategy="error")
        assert conf_err.status_code == 409
        assert conf_err.json()["code"] == "SKILL_NAME_CONFLICT"

        # Rename strategy preserves v2 and adds renamed copy
        ren = upload(conflict_strategy="rename", custom_name="refund-helper-zip")
        assert ren.status_code == 200
        assert ren.json()["data"]["skill"]["name"] == "refund-helper-zip"
        for version in (2, 3):
            expected = f"refund-helper-v{version}"
            assert (
                upload(preview_only="true").json()["data"]["preview"]["suggested_rename"]
                == expected
            )
            renamed = upload(conflict_strategy="rename").json()["data"]["skill"]
            assert renamed["name"] == expected and renamed["version"] == 1
            duplicate = upload(conflict_strategy="rename", custom_name=expected)
            assert (
                duplicate.status_code == 409 and duplicate.json()["code"] == "SKILL_NAME_CONFLICT"
            )

        # Invalid ZIPs (traversal, symlink, oversized file, corrupt ZIP)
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
        before = client.get("/api/v1/me/skills", headers=user_a_h).json()["data"]
        for blank in (" ", "\n\t"):
            skills = "/api/v1/me/skills"
            for rejected in (
                client.post(skills, headers=user_a_h, json=dict(name="empty", content=blank)),
                client.patch(f"{skills}/{skill_a_id}", headers=user_a_h, json=dict(content=blank)),
            ):
                assert rejected.status_code == 422
                assert rejected.json()["code"] == "SKILL_INVALID_PACKAGE"
            assert client.get(skills, headers=user_a_h).json()["data"] == before
        for bad_bytes, exp_code in bad_zips:
            bad_resp = upload(bad_bytes, conflict_strategy="overwrite")
            assert bad_resp.status_code == 422
            assert bad_resp.json()["code"] == exp_code
            assert client.get("/api/v1/me/skills", headers=user_a_h).json()["data"] == before

        # Confirm Alice's `refund-helper` was NOT corrupted by failed overwrites
        alice_orig = next(s for s in before["items"] if s["name"] == "refund-helper")
        assert alice_orig["version"] == 2
        assert "Alice Helper v2" in alice_orig["skill_md_content"]

        # Valid overwrite bumps version -> v3 and preserves multi-file tree
        ov = upload(conflict_strategy="overwrite")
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
        engine = client.app.state.engine
        snap_a = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_alice")
        snap_b = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_bob")
        assert any("Zip V3 Body" in s.skill_md_content for s in snap_a.enabled_skills)
        assert all("Bob Helper" not in s.skill_md_content for s in snap_a.enabled_skills)
        assert any("Bob Helper" in s.skill_md_content for s in snap_b.enabled_skills)

        # 4. Personal Env Vars: reserved names rejected, secret never echoed, blank preserves secret
        secret_tok = "tok_test_private_9988776655"

        def put_env(*rows):
            return client.put("/api/v1/me/env-vars", headers=user_a_h, json={"env_vars": rows})

        def put_report(tag, token):
            return put_env(
                dict(key="REPORT_ENV_TAG", value=tag, secret=False),
                dict(key="PARTNER_TOKEN", value=token, secret=True),
            )

        put_ok = put_report("staging_sandbox", secret_tok)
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
            bad_env = put_env(dict(key=bad_key, value="evil", secret=False))
            assert bad_env.status_code == 422
            assert bad_env.json()["code"] == "ENV_VAR_RESERVED_NAME"

        dup_env = put_env(
            dict(key="MY_VAR", value="1", secret=False), dict(key="my_var", value="2", secret=False)
        )
        assert dup_env.status_code == 422
        assert dup_env.json()["code"] == "ENV_VAR_DUPLICATE_KEY"

        # Editing plain var while leaving secret value blank preserves original encrypted secret!
        keep_secret = put_report("prod_readonly", None)
        assert keep_secret.status_code == 200
        assert secret_tok not in keep_secret.text

        # Runtime snapshot decrypts preserved secret cleanly for Alice
        snap_a2 = get_user_workspace_runtime_snapshot(engine, settings, user_id="usr_alice")
        assert snap_a2.env_vars["PARTNER_TOKEN"] == secret_tok
        assert snap_a2.env_vars["REPORT_ENV_TAG"] == "prod_readonly"
        # Verify zero plaintext secret in sqlite DB (`personal_env_vars` & `auth_audit_logs`)
        with sqlite3.connect(db_path) as conn:
            dump_rows = conn.execute(
                "SELECT plain_value, masked_value, ciphertext_b64 FROM personal_env_vars"
            ).fetchall()
            audit_rows = conn.execute("SELECT action, reason_code FROM auth_audit_logs").fetchall()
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
