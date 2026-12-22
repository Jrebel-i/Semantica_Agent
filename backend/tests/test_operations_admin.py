"""Tests for platform admin password change, Platform SK config, and infra healthchecks."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.operations.healthcheck import HttpInfraHealthChecker, InfraProbeResult
from semantica_agent.modules.operations.usecases import (
    PURPOSE_PLATFORM_INFRA_SECRET,
    list_infra_services,
)
from semantica_agent.request_budget import ModelBudget

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
PLAT_SK_SECRET = "sk-platform-distill-secret-2026"
INFRA_SECRET_VAL = "tei-embedding-secret-token-2026"
INFRA_BAD_CANDIDATE_SECRET = "bad-candidate-secret-should-scrub"


class FakeInfraHealthChecker:
    """Programmable isolated infra probe fake tracking resource IDs and cleanup."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.next_result: InfraProbeResult | None = None

    def probe_service(
        self,
        *,
        service_id: str,
        endpoint: str,
        params: dict[str, Any],
        secret: str | None,
    ) -> InfraProbeResult:
        probe_id = f"test_hc_{service_id}_{len(self.calls) + 1}"
        self.calls.append(
            {
                "service_id": service_id,
                "endpoint": endpoint,
                "params": params,
                "secret": secret,
                "probe_id": probe_id,
            }
        )
        if self.next_result is not None:
            res = self.next_result
            self.next_result = None
            return res
        return InfraProbeResult(
            ok=True,
            status="healthy",
            latency_ms=12,
            message="HTTP 200 OK",
            test_resource_id=probe_id,
            cleaned_up=True,
        )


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


def test_platform_operations_rbac_password_platform_sk_and_infra_probes(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
            "infra_allowed_host_patterns": "127.0.0.1,.internal.corp",
            "infra_health_stale_seconds": 60,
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

    fake_checker = FakeInfraHealthChecker()
    app = create_app(settings)
    app.state.infra_health_checker = fake_checker

    with TestClient(app) as client:
        # Two independent concurrent admin login sessions
        l1 = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        l2 = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert l1.status_code == 200 and l2.status_code == 200
        admin_h1 = {"Authorization": f"Bearer {l1.json()['data']['access_token']}"}
        admin_h2 = {"Authorization": f"Bearer {l2.json()['data']['access_token']}"}

        # Maintainer (has iam:grant_users but NOT admin:platform) & standard user MUST be denied
        maint_h = _seed_user(settings, user_id="usr_maint", username="maint", role_id="maintainer")
        user_h = _seed_user(settings, user_id="usr_norm", username="norm", role_id="user")

        for non_admin_h in (maint_h, user_h):
            for method, path, body in [
                ("GET", "/api/v1/admin/platform-sk", None),
                ("PUT", "/api/v1/admin/platform-sk", {"default_distill_model": "x"}),
                ("GET", "/api/v1/admin/infra/services", None),
                (
                    "PUT",
                    "/api/v1/admin/infra/services/embedding",
                    {"endpoint": "", "params": {}, "expected_version": 1},
                ),
                ("POST", "/api/v1/admin/infra/services/embedding/healthcheck", None),
                (
                    "PUT",
                    "/api/v1/admin/password",
                    {"old_password": "ValidAdminPass!2026", "new_password": "NewAdminPass!2026"},
                ),
            ]:
                resp = client.request(method, path, headers=non_admin_h, json=body)
                assert resp.status_code == 403, (method, path, resp.status_code)
                assert resp.json()["code"] == "IAM_PERMISSION_DENIED"

        # 1. Platform SK bind + preserve on ordinary edit + conflict + clear
        plat_get = client.get("/api/v1/admin/platform-sk", headers=admin_h1)
        assert plat_get.status_code == 200
        assert plat_get.json()["data"]["bound"] is False
        assert plat_get.json()["data"]["version"] == 1

        plat_bind = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h1,
            json={
                "base_url": "https://litellm-gateway.internal.corp/v1",
                "api_key": PLAT_SK_SECRET,
                "secret_action": "replace",
                "default_distill_model": "claude-sonnet-4",
                "default_verify_model": "gpt-4.1",
                "expected_version": 1,
            },
        )
        assert plat_bind.status_code == 200
        plat_d = plat_bind.json()["data"]
        assert plat_d["bound"] is True
        assert plat_d["version"] == 2
        assert PLAT_SK_SECRET not in plat_bind.text

        # Updating only models with `secret_action="keep"` MUST preserve the encrypted secret
        plat_edit_models = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h1,
            json={
                "base_url": "https://litellm-gateway.internal.corp/v1",
                "secret_action": "keep",
                "default_distill_model": "claude-sonnet-4-5",
                "default_verify_model": "gpt-4.1-mini",
                "expected_version": 2,
            },
        )
        assert plat_edit_models.status_code == 200
        assert plat_edit_models.json()["data"]["bound"] is True
        assert plat_edit_models.json()["data"]["version"] == 3

        # Confirm encrypted ciphertext actually decrypts to original PLAT_SK_SECRET
        check_eng = create_db_engine(settings.database_url)
        try:
            resolved_plat = resolve_credential_secret(
                check_eng,
                settings,
                owner_type="platform",
                owner_id="platform",
                purpose=PURPOSE_PLATFORM_LLM_SK,
            )
            assert resolved_plat.secret == PLAT_SK_SECRET
        finally:
            check_eng.dispose()

        # Stale version -> 409; unapproved gateway -> 422
        plat_conflict = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h1,
            json={
                "base_url": "https://litellm-gateway.internal.corp/v1",
                "secret_action": "keep",
                "default_distill_model": "stale",
                "expected_version": 2,
            },
        )
        assert plat_conflict.status_code == 409
        assert plat_conflict.json()["code"] == "CONFIG_VERSION_CONFLICT"

        plat_bad_gw = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h1,
            json={
                "base_url": "https://evil-unapproved.example/v1",
                "secret_action": "keep",
                "default_distill_model": "bad",
                "expected_version": 3,
            },
        )
        assert plat_bad_gw.status_code == 422
        assert plat_bad_gw.json()["code"] == "CREDENTIAL_GATEWAY_NOT_APPROVED"

        plat_clear = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h1,
            json={
                "base_url": "https://litellm-gateway.internal.corp/v1",
                "secret_action": "clear",
                "default_distill_model": "claude-sonnet-4-5",
                "default_verify_model": "gpt-4.1-mini",
                "expected_version": 3,
            },
        )
        assert plat_clear.status_code == 200
        assert plat_clear.json()["data"]["bound"] is False

        # 2. Infra services list, candidate validation + rollback, keep secret, rebuild flag, stale
        infra_list = client.get("/api/v1/admin/infra/services", headers=admin_h1)
        assert infra_list.status_code == 200
        svcs = infra_list.json()["data"]["items"]
        assert [s["service_id"] for s in svcs] == [
            "embedding",
            "rerank",
            "langfuse",
        ]
        assert all(s["health_status"] == "unconfigured" for s in svcs)

        for retired in ("neo4j", "milvus"):
            path = f"/api/v1/admin/infra/services/{retired}"
            update = client.put(
                path, headers=admin_h1, json={"endpoint": "", "expected_version": 1}
            )
            assert update.status_code == 404
            assert client.post(path + "/healthcheck", headers=admin_h1).status_code == 404
        assert not fake_checker.calls

        # Reject disallowed host or embedded userinfo URL
        bad_host = client.put(
            "/api/v1/admin/infra/services/embedding",
            headers=admin_h1,
            json={
                "endpoint": "http://169.254.169.254/latest",
                "params": {"dim": 1024},
                "secret_action": "keep",
                "expected_version": 1,
            },
        )
        assert bad_host.status_code == 403
        assert bad_host.json()["code"] == "INFRA_TARGET_NOT_ALLOWED"

        embedded_creds = client.put(
            "/api/v1/admin/infra/services/embedding",
            headers=admin_h1,
            json={
                "endpoint": "http://user:pass@tei.internal.corp:8080/embed",
                "params": {"dim": 1024},
                "secret_action": "keep",
                "expected_version": 1,
            },
        )
        assert embedded_creds.status_code == 422

        # Registration must pin a model version even before a project exists.
        for invalid in ({"dim": 1024}, {"dim": 16001, "model_version": "v1"}):
            rejected = client.put(
                "/api/v1/admin/infra/services/embedding",
                headers=admin_h1,
                json={
                    "endpoint": "http://tei.internal.corp:8080/embed",
                    "params": invalid,
                    "secret_action": "replace",
                    "access_secret": INFRA_SECRET_VAL,
                    "expected_version": 1,
                },
            )
            assert rejected.status_code == 422
        assert not fake_checker.calls

        # Valid candidate verifies via healthcheck before saving + records isolated probe cleanup
        good_emb = client.put(
            "/api/v1/admin/infra/services/embedding",
            headers=admin_h1,
            json={
                "endpoint": "http://tei.internal.corp:8080/embed",
                "params": {"model": "BAAI/bge-m3", "model_version": "v1", "dim": 1024},
                "secret_action": "replace",
                "access_secret": INFRA_SECRET_VAL,
                "expected_version": 1,
            },
        )
        assert good_emb.status_code == 200
        emb_data = good_emb.json()["data"]
        assert emb_data["version"] == 2
        assert emb_data["health_status"] == "healthy"
        assert emb_data["secret_bound"] is True
        assert emb_data["last_probe_cleaned"] is True
        assert emb_data["last_probe_resource"].startswith("test_hc_embedding_")
        assert INFRA_SECRET_VAL not in good_emb.text

        # Candidate failure rolls back cleanly without changing config/secret & scrubs error
        fake_checker.next_result = InfraProbeResult(
            ok=False,
            status="unhealthy",
            latency_ms=42,
            message=f"Rejected auth token {INFRA_BAD_CANDIDATE_SECRET}",
            test_resource_id="test_hc_embedding_fail",
            cleaned_up=True,
        )
        bad_candidate = client.put(
            "/api/v1/admin/infra/services/embedding",
            headers=admin_h1,
            json={
                "endpoint": "http://bad-tei.internal.corp:8080/embed",
                "params": {"model": "broken", "model_version": "v1", "dim": 512},
                "secret_action": "replace",
                "access_secret": INFRA_BAD_CANDIDATE_SECRET,
                "expected_version": 2,
            },
        )
        assert bad_candidate.status_code == 422
        assert bad_candidate.json()["code"] == "INFRA_CANDIDATE_VALIDATION_FAILED"
        assert INFRA_BAD_CANDIDATE_SECRET not in bad_candidate.text
        assert "[REDACTED]" in bad_candidate.text

        # Verify original endpoint & secret survived untouched
        after_fail_list = client.get("/api/v1/admin/infra/services", headers=admin_h1)
        emb_after_fail = next(
            s for s in after_fail_list.json()["data"]["items"] if s["service_id"] == "embedding"
        )
        assert emb_after_fail["endpoint"] == "http://tei.internal.corp:8080/embed"
        assert emb_after_fail["version"] == 2
        assert emb_after_fail["params"]["dim"] == 1024

        # Changing dim with secret_action="keep" marks requires_rebuild=True & preserves secret
        edit_dim = client.put(
            "/api/v1/admin/infra/services/embedding",
            headers=admin_h1,
            json={
                "endpoint": "http://tei.internal.corp:8080/embed",
                "params": {"model": "BAAI/bge-m3", "model_version": "v1", "dim": 1536},
                "secret_action": "keep",
                "expected_version": 2,
            },
        )
        assert edit_dim.status_code == 200
        assert edit_dim.json()["data"]["requires_rebuild"] is True
        assert edit_dim.json()["data"]["secret_bound"] is True

        check_eng = create_db_engine(settings.database_url)
        try:
            resolved_emb = resolve_credential_secret(
                check_eng,
                settings,
                owner_type="platform",
                owner_id="infra:embedding",
                purpose=PURPOSE_PLATFORM_INFRA_SECRET,
            )
            assert resolved_emb.secret == INFRA_SECRET_VAL

            # Timeout probe produces status="unknown" & snapshot becomes stale later
            fake_checker.next_result = InfraProbeResult(
                ok=False,
                status="unknown",
                latency_ms=5000,
                message="Health probe timed out",
                test_resource_id="test_hc_embedding_to",
                cleaned_up=True,
            )
            hc_res = client.post(
                "/api/v1/admin/infra/services/embedding/healthcheck",
                headers=admin_h1,
            )
            assert hc_res.status_code == 200
            assert hc_res.json()["data"]["health_status"] == "unknown"
            measured_at = hc_res.json()["data"]["last_checked_at_utc"]

            from semantica_agent.modules.iam.usecases import resolve_authenticated_session

            actor_obj = resolve_authenticated_session(
                check_eng, settings, l1.json()["data"]["access_token"]
            )
            stale_view = list_infra_services(
                check_eng,
                settings,
                actor=actor_obj,
                now=datetime.now(UTC) + timedelta(seconds=120),
            )
            stale_emb = next(s for s in stale_view.items if s.service_id == "embedding")
            assert stale_emb.snapshot_stale is True
            # Refresh must NOT overwrite last_checked_at_utc with page refresh time
            assert stale_emb.last_checked_at_utc == measured_at
        finally:
            check_eng.dispose()

        # Zero secrets in DB / audit logs
        conn = sqlite3.connect(db_path)
        try:
            audits = str(conn.execute("SELECT * FROM auth_audit_logs").fetchall())
            infra_rows = str(conn.execute("SELECT * FROM infra_services").fetchall())
            for secret_val in (PLAT_SK_SECRET, INFRA_SECRET_VAL, INFRA_BAD_CANDIDATE_SECRET):
                assert secret_val not in audits
                assert secret_val not in infra_rows
        finally:
            conn.close()

        # 3. Admin password change: wrong old password -> 401; valid change revokes ALL sessions
        bad_old = client.put(
            "/api/v1/admin/password",
            headers=admin_h1,
            json={
                "old_password": "WrongOldPassword!99",
                "new_password": "RotatedAdminPass!2026",
            },
        )
        assert bad_old.status_code == 401

        weak_new = client.put(
            "/api/v1/admin/password",
            headers=admin_h1,
            json={"old_password": "ValidAdminPass!2026", "new_password": "admin123456"},
        )
        assert weak_new.status_code == 422

        pw_ok = client.put(
            "/api/v1/admin/password",
            headers=admin_h1,
            json={
                "old_password": "ValidAdminPass!2026",
                "new_password": "RotatedAdminPass!2026",
            },
        )
        assert pw_ok.status_code == 200
        assert pw_ok.json()["data"]["revoked_sessions_count"] >= 2

        # Both session 1 and concurrent session 2 are immediately invalid
        assert client.get("/api/v1/admin/platform-sk", headers=admin_h1).status_code == 401
        assert client.get("/api/v1/admin/platform-sk", headers=admin_h2).status_code == 401

        # Old password login fails, new password succeeds
        old_login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert old_login.status_code == 401
        new_login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "RotatedAdminPass!2026"},
        )
        assert new_login.status_code == 200


def test_http_infra_health_checker_live_probes() -> None:
    """Exercise HttpInfraHealthChecker against a real HTTP server for 200, 503, and scrubbing."""
    mode = {"status": 200, "seen_probe": "", "seen_auth": ""}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            mode["seen_probe"] = str(self.headers.get("X-Semantica-Probe-Resource") or "")
            mode["seen_auth"] = str(self.headers.get("Authorization") or "")
            self.send_response(int(mode["status"]))
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        checker = HttpInfraHealthChecker(timeout_seconds=3.0)
        ok_res = checker.probe_service(
            service_id="rerank",
            endpoint=f"http://127.0.0.1:{port}/health",
            params={},
            secret="probe-secret-123",
        )
        assert ok_res.ok is True
        assert ok_res.status == "healthy"
        assert ok_res.cleaned_up is True
        assert mode["seen_probe"].startswith("test_hc_rerank_")
        assert mode["seen_auth"] == "Bearer probe-secret-123"

        mode["status"] = 503
        fail_res = checker.probe_service(
            service_id="rerank",
            endpoint=f"http://127.0.0.1:{port}/health",
            params={},
            secret="probe-secret-123",
        )
        assert fail_res.ok is False
        assert fail_res.status == "unhealthy"
        assert fail_res.cleaned_up is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_platform_slots_preserve_omissions_and_serialize_updates(migrated_settings_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    settings, _ = migrated_settings_factory()
    admin = _seed_user(settings, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/platform-sk"
    slots = dict(
        default_distill_model="primary",
        default_verify_model="first",
        secondary_verify_model="second",
    )
    with TestClient(create_app(settings), headers=admin) as client:
        assert client.put(url, json=slots).status_code == 200
        saved = client.put(url, json={}).json()["data"]
        for field, value in slots.items():
            assert saved[field] == value
            assert client.put(url, json={field: None}).status_code == 422
        assert saved["verification_policy"]["independent_verifier_count"] == 2
        for change in [
            dict(default_verify_model=" "),
            dict(default_verify_model="primary"),
            dict(secondary_verify_model=" first "),
            dict(default_distill_model="second"),
        ]:
            response = client.put(url, json=change)
            assert response.status_code == 422 and response.json()["code"] == "VALIDATION_ERROR"
        gate = Barrier(2)

        def update(name):
            gate.wait(timeout=10)
            return client.put(
                url, json=dict(expected_version=saved["version"], secondary_verify_model=name)
            )

        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(update, ["left", "right"]))
        assert sorted((r.status_code, r.json()["code"]) for r in responses) == [
            (200, "OK"),
            (409, "CONFIG_VERSION_CONFLICT"),
        ]
        for field in reversed(slots):
            assert client.put(url, json={field: ""}).json()["data"][field] == ""


def test_omitted_base_url_preserves_non_default_approved_gateway(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    alt_gateway = "https://alt-gateway.internal.corp/v1"
    settings = settings.model_copy(
        update={"approved_litellm_base_urls": f"{settings.default_litellm_base_url},{alt_gateway}"}
    )
    admin = _seed_user(settings, user_id="ops-gw", username="ops-gw", role_id="admin")
    url = "/api/v1/admin/platform-sk"
    with TestClient(create_app(settings), headers=admin) as client:
        first = client.put(
            url,
            json={"base_url": alt_gateway, "default_distill_model": "gen-1"},
        )
        assert first.status_code == 200
        assert first.json()["data"]["base_url"] == alt_gateway
        second = client.put(url, json={"default_verify_model": "ver-1"})
        assert second.status_code == 200
        assert second.json()["data"]["base_url"] == alt_gateway
        assert second.json()["data"]["default_distill_model"] == "gen-1"
        assert second.json()["data"]["default_verify_model"] == "ver-1"


def test_admin_sees_deployed_model_limits_and_read_only_budget_versions(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    admin = _seed_user(settings, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/platform-sk"
    with TestClient(create_app(settings)) as client:
        response = client.get(url, headers=admin)
        assert response.status_code == 200
        budgets = response.json()["data"]["model_budgets"]
        assert [row["model"] for row in budgets] == ["qwen-max", "qwen-plus"]
        assert budgets[0] == {
            "model": "qwen-max",
            "source": "deployment",
            "count_method": "utf8_bytes",
            "window": 32000,
            "output": 4096,
            "output_reserve": 4096,
            "margin": 1024,
            "target_input": 40000,
            "input_limit": 26880,
            "audit_output": None,
            "audit_output_reserve": None,
            "audit_response_bytes": None,
            "audit_target_input": None,
            "audit_input_limit": None,
            "version": settings.platform_model_budgets["qwen-max"].version,
        }
        forged = client.put(
            url,
            headers=admin,
            json={"model_budgets": [], "default_verify_model": "unknown"},
        )
        assert forged.status_code == 200
        assert forged.json()["data"]["model_budgets"] == budgets
        assert client.get(url).status_code == 401
        maint = _seed_user(settings, user_id="maint", username="maint", role_id="maintainer")
        denied = client.get(url, headers=maint)
        assert denied.status_code == 403
        assert "qwen-max" not in denied.text

    revised = settings.model_copy(
        update={
            "platform_model_budgets": {
                "qwen-max": ModelBudget(
                    window=128000, output=16000, margin=500, target_input=18000
                ),
                "qwen-plus": ModelBudget(window=8000, output=8000, margin=100),
            }
        }
    )
    with TestClient(create_app(revised)) as client:
        rows = client.get(url, headers=admin).json()["data"]["model_budgets"]
        assert rows[0]["version"] != budgets[0]["version"]
        assert rows[0]["input_limit"] == 18000
        assert rows[0]["output_reserve"] == 8000
        assert rows[1]["input_limit"] == 0
