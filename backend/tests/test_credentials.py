"""Tests for 4-class credential isolation, AES-GCM AAD integrity, and resumable KEK rotation."""

import base64
import json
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
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.credentials.crypto import (
    derive_kek,
    derive_signed_link_subkey,
)
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    PURPOSE_PROJECT_DTB_PULL_KEY,
    PURPOSE_USER_DTB_DEV_KEY,
    PURPOSE_USER_LITELLM_SK,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


def _seed_user_headers(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    display_name: str,
    role_id: str = "user",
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
                    display_name=display_name,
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

    token = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {token}"}


def test_four_credential_classes_isolation_no_fallback_and_validation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, _ = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": "v1:test-master-v1-secret-material-001",
            "credential_active_key_version": "v1",
            "default_litellm_base_url": "https://litellm-gateway.internal.corp/v1",
            "approved_litellm_base_urls": (
                "https://litellm-gateway.internal.corp/v1,https://litellm-staging.internal.corp/v1"
            ),
        }
    )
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

    user_a_headers = _seed_user_headers(
        settings, user_id="usr_cred_a", username="alice", display_name="艾丽斯"
    )
    user_b_headers = _seed_user_headers(
        settings, user_id="usr_cred_b", username="bob", display_name="鲍勃"
    )

    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login.status_code == 200
        admin_headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        # Create one warehouse and one knowledge_only project.
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_dw",
                    "name": "数仓项目",
                    "type": "warehouse",
                    "initial_members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_headers,
                json={
                    "id": "proj_kb",
                    "name": "纯知识项目",
                    "type": "knowledge_only",
                    "initial_members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
                },
            ).status_code
            == 201
        )

        # Unapproved gateway URL rejected.
        bad_gw = client.put(
            "/api/v1/me/credentials/litellm-sk",
            headers=user_a_headers,
            json={
                "base_url": "https://unapproved.attacker.invalid/v1",
                "api_key": "sk-alice-secret-1111",
            },
        )
        assert bad_gw.status_code == 422
        assert bad_gw.json()["code"] == "CREDENTIAL_GATEWAY_NOT_APPROVED"

        # Bind all 4 classes independently.
        r1 = client.put(
            "/api/v1/me/credentials/litellm-sk",
            headers=user_a_headers,
            json={
                "base_url": "https://litellm-staging.internal.corp/v1/",
                "api_key": "sk-alice-secret-1111",
            },
        )
        assert r1.status_code == 200
        assert r1.json()["data"]["masked_key"] == "sk-••••1111"
        assert "sk-alice-secret-1111" not in r1.text

        r2 = client.put(
            "/api/v1/me/credentials/dtb-dev-key",
            headers=user_a_headers,
            json={"dev_key": "dtb-alice-readonly-2222"},
        )
        assert r2.status_code == 200
        assert r2.json()["data"]["masked_key"] == "dtb••••2222"

        r3 = client.put(
            "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
            headers=admin_headers,
            json={"pull_key": "pull-projdw-3333"},
        )
        assert r3.status_code == 200

        r4 = client.put(
            "/api/v1/admin/credentials/platform-sk",
            headers=admin_headers,
            json={"api_key": "sk-platform-zonea-4444"},
        )
        assert r4.status_code == 200

        # Pure knowledge project rejects Service Pull Key; non-admin rejected on admin endpoints.
        assert (
            client.put(
                "/api/v1/projects/proj_kb/credentials/dtb-pull-key",
                headers=admin_headers,
                json={"pull_key": "pull-should-fail-0000"},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/v1/admin/credentials/platform-sk",
                headers=user_a_headers,
                json={"api_key": "sk-denied-5555"},
            ).status_code
            == 403
        )

        # Session & personal status return masked previews ONLY for Alice, NEVER for Bob.
        sess_a = client.get("/api/v1/auth/session", headers=user_a_headers).json()["data"]
        assert sess_a["credential_status"]["litellm_sk_bound"] is True
        assert sess_a["credential_status"]["litellm_sk_masked"] == "sk-••••1111"
        assert sess_a["credential_status"]["dtb_dev_key_bound"] is True

        me_b = client.get("/api/v1/me/credentials", headers=user_b_headers).json()["data"]
        assert me_b["litellm_sk_bound"] is False
        assert me_b["dtb_dev_key_bound"] is False
        assert me_b["online_chat_available"] is False
        assert me_b["sql_generation_available"] is True
        assert me_b["sql_execution_available"] is False

        # Strict purpose & owner resolution (zero fallback).
        check_engine = create_db_engine(settings.database_url)
        try:
            assert (
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="user",
                    owner_id="usr_cred_a",
                    purpose=PURPOSE_USER_LITELLM_SK,
                ).secret
                == "sk-alice-secret-1111"
            )
            assert (
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="user",
                    owner_id="usr_cred_a",
                    purpose=PURPOSE_USER_DTB_DEV_KEY,
                ).secret
                == "dtb-alice-readonly-2222"
            )
            assert (
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="project",
                    owner_id="proj_dw",
                    purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
                ).secret
                == "pull-projdw-3333"
            )
            assert (
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="platform",
                    owner_id="platform",
                    purpose=PURPOSE_PLATFORM_LLM_SK,
                ).secret
                == "sk-platform-zonea-4444"
            )

            # Bob NEVER falls back to Alice's SK or Platform SK!
            with pytest.raises(AppError) as missing_b_llm:
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="user",
                    owner_id="usr_cred_b",
                    purpose=PURPOSE_USER_LITELLM_SK,
                )
            assert missing_b_llm.value.status_code == 412
            assert missing_b_llm.value.code == "CREDENTIAL_MISSING_USER_LITELLM_SK"

            # Unbinding Alice's DTB key succeeds & refuses fallback to Project Service Pull Key!
            assert (
                client.delete(
                    "/api/v1/me/credentials/dtb-dev-key", headers=user_a_headers
                ).status_code
                == 200
            )
            with pytest.raises(AppError) as missing_a_dtb:
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="user",
                    owner_id="usr_cred_a",
                    purpose=PURPOSE_USER_DTB_DEV_KEY,
                )
            assert missing_a_dtb.value.status_code == 412
            assert missing_a_dtb.value.code == "CREDENTIAL_MISSING_USER_DTB_DEV_KEY"

            me_a_after = client.get("/api/v1/me/credentials", headers=user_a_headers).json()["data"]
            assert me_a_after["online_chat_available"] is True
            assert me_a_after["sql_generation_available"] is True
            assert me_a_after["sql_execution_available"] is False

            # Unbinding Alice's SK refuses fallback to Platform SK!
            assert (
                client.delete(
                    "/api/v1/me/credentials/litellm-sk", headers=user_a_headers
                ).status_code
                == 200
            )
            with pytest.raises(AppError) as missing_a_llm:
                resolve_credential_secret(
                    check_engine,
                    settings,
                    owner_type="user",
                    owner_id="usr_cred_a",
                    purpose=PURPOSE_USER_LITELLM_SK,
                )
            assert missing_a_llm.value.status_code == 412
        finally:
            check_engine.dispose()


def test_aead_tampering_cross_owner_swap_rotation_resumption_and_zero_plaintext(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    base_settings, db_path = migrated_settings_factory()
    v1_settings = base_settings.model_copy(
        update={
            "credential_master_keys": "v1:kek-material-version-one-111",
            "credential_active_key_version": "v1",
        }
    )
    assert derive_kek("kek-material-version-one-111", "v1") != derive_signed_link_subkey(
        "kek-material-version-one-111", "v1"
    )

    engine = create_db_engine(v1_settings.database_url)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    user_a = _seed_user_headers(
        v1_settings, user_id="usr_swap_a", username="swapa", display_name="用户甲"
    )
    user_b = _seed_user_headers(
        v1_settings, user_id="usr_swap_b", username="swapb", display_name="用户乙"
    )

    secrets_used = [
        "sk-alice-kekv1-alpha",
        "dtb-alice-kekv1-beta",
        "sk-bob-kekv1-gamma",
        "sk-platform-kekv1-delta",
    ]

    with TestClient(create_app(v1_settings)) as client:
        admin_tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {admin_tok}"}

        assert (
            client.put(
                "/api/v1/me/credentials/litellm-sk",
                headers=user_a,
                json={"api_key": secrets_used[0]},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/me/credentials/dtb-dev-key",
                headers=user_a,
                json={"dev_key": secrets_used[1]},
            ).status_code
            == 200
        )
        # Re-encrypting the same secret generates a fresh random nonce every write.
        with sqlite3.connect(db_path) as conn:
            first_nonce = conn.execute(
                "SELECT nonce_b64 FROM credentials "
                "WHERE owner_id = 'usr_swap_a' AND purpose = 'user_litellm_sk'"
            ).fetchone()[0]
        assert (
            client.put(
                "/api/v1/me/credentials/litellm-sk",
                headers=user_a,
                json={"api_key": secrets_used[0]},
            ).status_code
            == 200
        )
        with sqlite3.connect(db_path) as conn:
            second_nonce = conn.execute(
                "SELECT nonce_b64 FROM credentials "
                "WHERE owner_id = 'usr_swap_a' AND purpose = 'user_litellm_sk'"
            ).fetchone()[0]
        assert first_nonce != second_nonce

        assert (
            client.put(
                "/api/v1/me/credentials/litellm-sk",
                headers=user_b,
                json={"api_key": secrets_used[2]},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/admin/credentials/platform-sk",
                headers=admin_h,
                json={"api_key": secrets_used[3]},
            ).status_code
            == 200
        )

    # Phase 2: Tampering & cross-user/cross-purpose ciphertext swap detection.
    probe_engine = create_db_engine(v1_settings.database_url)
    try:
        with sqlite3.connect(db_path) as conn:
            row_a_llm = conn.execute(
                "SELECT nonce_b64, ciphertext_b64 FROM credentials "
                "WHERE owner_id = 'usr_swap_a' AND purpose = 'user_litellm_sk'"
            ).fetchone()
            row_b_llm = conn.execute(
                "SELECT nonce_b64, ciphertext_b64 FROM credentials "
                "WHERE owner_id = 'usr_swap_b' AND purpose = 'user_litellm_sk'"
            ).fetchone()

            # Swap A's ciphertext into B's row (same purpose, different owner_id -> AAD fails!)
            conn.execute(
                "UPDATE credentials SET nonce_b64 = ?, ciphertext_b64 = ? "
                "WHERE owner_id = 'usr_swap_b' AND purpose = 'user_litellm_sk'",
                (row_a_llm[0], row_a_llm[1]),
            )
            conn.commit()
        with pytest.raises(AppError) as swap_owner_err:
            resolve_credential_secret(
                probe_engine,
                v1_settings,
                owner_type="user",
                owner_id="usr_swap_b",
                purpose=PURPOSE_USER_LITELLM_SK,
            )
        assert swap_owner_err.value.code == "CREDENTIAL_INTEGRITY_ERROR"

        # Swap A's LiteLLM ciphertext into A's DTB row (same owner, different purpose -> AAD fails!)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE credentials SET nonce_b64 = ?, ciphertext_b64 = ? "
                "WHERE owner_id = 'usr_swap_b' AND purpose = 'user_litellm_sk'",
                (row_b_llm[0], row_b_llm[1]),
            )
            conn.execute(
                "UPDATE credentials SET nonce_b64 = ?, ciphertext_b64 = ? "
                "WHERE owner_id = 'usr_swap_a' AND purpose = 'user_dtb_dev_key'",
                (row_a_llm[0], row_a_llm[1]),
            )
            conn.commit()
        with pytest.raises(AppError) as swap_purpose_err:
            resolve_credential_secret(
                probe_engine,
                v1_settings,
                owner_type="user",
                owner_id="usr_swap_a",
                purpose=PURPOSE_USER_DTB_DEV_KEY,
            )
        assert swap_purpose_err.value.code == "CREDENTIAL_INTEGRITY_ERROR"

        # Restore A's DTB ciphertext, then tamper 1 byte in Bob's ciphertext -> tag fails!
        with ClientCtxRestore(v1_settings, user_a, secrets_used[1]):
            pass
        raw_b = bytearray(base64.b64decode(row_b_llm[1]))
        raw_b[0] ^= 0xFF
        tampered_b64 = base64.b64encode(bytes(raw_b)).decode("ascii")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE credentials SET ciphertext_b64 = ? "
                "WHERE owner_id = 'usr_swap_b' AND purpose = 'user_litellm_sk'",
                (tampered_b64,),
            )
            conn.commit()
        with pytest.raises(AppError) as tamper_err:
            resolve_credential_secret(
                probe_engine,
                v1_settings,
                owner_type="user",
                owner_id="usr_swap_b",
                purpose=PURPOSE_USER_LITELLM_SK,
            )
        assert tamper_err.value.code == "CREDENTIAL_INTEGRITY_ERROR"

        # Restore Bob cleanly before rotation test.
        with ClientCtxRestore(v1_settings, user_b, secrets_used[2], purpose="llm"):
            pass
    finally:
        probe_engine.dispose()

    # Phase 3: Multi-version KEK (`v1` + `v2`), interrupted rotation -> resume -> drop `v1`.
    dual_kek_settings = base_settings.model_copy(
        update={
            "credential_master_keys": (
                "v1:kek-material-version-one-111,v2:kek-material-version-two-222"
            ),
            "credential_active_key_version": "v2",
        }
    )
    with TestClient(create_app(dual_kek_settings)) as rot_client:
        admin_tok = rot_client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {admin_tok}"}

        part1 = rot_client.post(
            "/api/v1/admin/credentials/rotate",
            headers=admin_h,
            json={"target_key_version": "v2", "max_items": 2},
        )
        assert part1.status_code == 200
        d1 = part1.json()["data"]
        assert d1["status"] == "interrupted"
        assert d1["total_count"] == 4
        assert d1["rotated_count"] == 2
        assert d1["remaining_count"] == 2
        run_id = d1["run_id"]

        # Mid-rotation: BOTH v1 and v2 rows decrypt cleanly without disruption!
        mid_engine = create_db_engine(dual_kek_settings.database_url)
        try:
            assert (
                resolve_credential_secret(
                    mid_engine,
                    dual_kek_settings,
                    owner_type="user",
                    owner_id="usr_swap_a",
                    purpose=PURPOSE_USER_LITELLM_SK,
                ).secret
                == secrets_used[0]
            )
            assert (
                resolve_credential_secret(
                    mid_engine,
                    dual_kek_settings,
                    owner_type="platform",
                    owner_id="platform",
                    purpose=PURPOSE_PLATFORM_LLM_SK,
                ).secret
                == secrets_used[3]
            )
        finally:
            mid_engine.dispose()

        # Resume interrupted run until completed.
        part2 = rot_client.post(
            "/api/v1/admin/credentials/rotate",
            headers=admin_h,
            json={"run_id": run_id},
        )
        assert part2.status_code == 200
        d2 = part2.json()["data"]
        assert d2["status"] == "completed"
        assert d2["rotated_count"] == 4
        assert d2["verified_count"] == 4
        assert d2["remaining_count"] == 0

        status_get = rot_client.get(
            f"/api/v1/admin/credentials/rotations/{run_id}",
            headers=admin_h,
        )
        assert status_get.status_code == 200
        assert status_get.json()["data"]["status"] == "completed"

    # Drop v1 KEK completely: every credential MUST still decrypt cleanly under v2-only!
    v2_only_settings = base_settings.model_copy(
        update={
            "credential_master_keys": "v2:kek-material-version-two-222",
            "credential_active_key_version": "v2",
        }
    )
    v2_engine = create_db_engine(v2_only_settings.database_url)
    try:
        assert (
            resolve_credential_secret(
                v2_engine,
                v2_only_settings,
                owner_type="user",
                owner_id="usr_swap_a",
                purpose=PURPOSE_USER_LITELLM_SK,
            ).secret
            == secrets_used[0]
        )
        assert (
            resolve_credential_secret(
                v2_engine,
                v2_only_settings,
                owner_type="user",
                owner_id="usr_swap_a",
                purpose=PURPOSE_USER_DTB_DEV_KEY,
            ).secret
            == secrets_used[1]
        )
        assert (
            resolve_credential_secret(
                v2_engine,
                v2_only_settings,
                owner_type="user",
                owner_id="usr_swap_b",
                purpose=PURPOSE_USER_LITELLM_SK,
            ).secret
            == secrets_used[2]
        )
        assert (
            resolve_credential_secret(
                v2_engine,
                v2_only_settings,
                owner_type="platform",
                owner_id="platform",
                purpose=PURPOSE_PLATFORM_LLM_SK,
            ).secret
            == secrets_used[3]
        )
    finally:
        v2_engine.dispose()

    # Verify zero plaintext anywhere in DB audit logs, rotation ledger, or app logs.
    with sqlite3.connect(db_path) as conn:
        audit_dump = json.dumps(
            conn.execute(
                "SELECT action, reason_code, actor_username FROM auth_audit_logs"
            ).fetchall()
        )
        rot_dump = json.dumps(
            conn.execute(
                "SELECT run_id, status, last_error FROM credential_rotation_runs"
            ).fetchall()
        )
    for secret in secrets_used:
        assert secret not in audit_dump
        assert secret not in rot_dump
        assert secret not in caplog.text
    for mater in ("kek-material-version-one-111", "kek-material-version-two-222"):
        assert mater not in audit_dump
        assert mater not in caplog.text


class ClientCtxRestore:
    """Helper context to re-bind a clean test secret via FastAPI after DB tamper test."""

    def __init__(
        self,
        settings: Settings,
        headers: dict[str, str],
        secret: str,
        *,
        purpose: str = "dtb",
    ) -> None:
        self._settings = settings
        self._headers = headers
        self._secret = secret
        self._purpose = purpose

    def __enter__(self) -> None:
        with TestClient(create_app(self._settings)) as client:
            if self._purpose == "llm":
                resp = client.put(
                    "/api/v1/me/credentials/litellm-sk",
                    headers=self._headers,
                    json={"api_key": self._secret},
                )
            else:
                resp = client.put(
                    "/api/v1/me/credentials/dtb-dev-key",
                    headers=self._headers,
                    json={"dev_key": self._secret},
                )
            assert resp.status_code == 200

    def __exit__(self, *args: object) -> None:
        _ = args
