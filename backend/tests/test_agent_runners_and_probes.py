"""Tests for S13.2 pi runner readiness, upgrades, and LiteLLM capability probing."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.operations.probing import (
    SAFE_THINKING_PROMPT,
    SAFE_VISION_PNG_DATA_URL,
    HttpAgentRunnerVerifier,
    HttpLiteLlmModelProber,
    ModelProbeResult,
    RunnerVerificationResult,
)
from semantica_agent.modules.operations.runners import list_ready_runners_and_capabilities

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
PERSONAL_LITELLM_SECRET = "sk-personal-probe-key-9911"
PLAT_LITELLM_SECRET = "sk-platform-distill-only-7722"
DIGEST_PI_V1 = "sha256:" + ("a" * 64)
DIGEST_PI_V2_BAD = "sha256:" + ("b" * 64)
DIGEST_PI_V2_GOOD = "sha256:" + ("c" * 64)
DIGEST_CUSTOM_V1 = "sha256:" + ("d" * 64)


class FakeRunnerVerifier:
    """Deterministic runner startup & protocol handshake fake."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.next_result: RunnerVerificationResult | None = None
        self.on_call: Callable[[], None] | None = None

    def verify_runner(
        self,
        *,
        agent_id: str,
        npm_package: str,
        pinned_version: str,
        protocol_family: str,
        image_digest: str,
    ) -> RunnerVerificationResult:
        self.calls.append(
            {
                "agent_id": agent_id,
                "npm_package": npm_package,
                "pinned_version": pinned_version,
                "protocol_family": protocol_family,
                "image_digest": image_digest,
            }
        )
        if self.on_call is not None:
            fn = self.on_call
            self.on_call = None
            fn()
        if self.next_result is not None:
            res = self.next_result
            self.next_result = None
            return res
        return RunnerVerificationResult(
            ok=True,
            status="ready",
            startup_ok=True,
            handshake_ok=True,
            protocol_capabilities={
                "streaming": True,
                "mcp_http": True,
                "tool_cancel": True,
            },
            latency_ms=42,
            diagnostic="Startup & RPC handshake passed",
        )


class FakeModelProber:
    """Deterministic LiteLLM model capability prober fake."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.next_result: ModelProbeResult | None = None
        self.on_call: Callable[[], None] | None = None

    def probe_model(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
    ) -> ModelProbeResult:
        self.calls.append(
            {
                "base_url": base_url,
                "api_key": api_key,
                "model_id": model_id,
            }
        )
        if self.on_call is not None:
            fn = self.on_call
            self.on_call = None
            fn()
        if self.next_result is not None:
            res = self.next_result
            self.next_result = None
            return res
        return ModelProbeResult(
            vision_status="supported",
            thinking_status="supported",
            thinking_levels=["off", "low", "medium", "high"],
            probe_status="ok",
            latency_ms=35,
            diagnostic=None,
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


def runner_catalog():
    from semantica_agent.config import ChatSandboxSettings, RunnerImage

    def build(agent, package, version, family, digest):
        return RunnerImage(
            agent_id=agent,
            npm_package=package,
            pinned_version=version,
            protocol_family=family,
            image="test/" + agent + "@" + digest,
        )

    return ChatSandboxSettings(
        context="fixture",
        namespace="sessions",
        app_namespace="app",
        image="test/pi@" + DIGEST_PI_V1,
        runner_images=[
            build("pi", "@mariozechner/pi-coding-agent", "0.53.0", "pi_rpc", DIGEST_PI_V2_BAD),
            build("pi", "@mariozechner/pi-coding-agent", "0.53.1", "pi_rpc", DIGEST_PI_V2_GOOD),
            build("pi", "@mariozechner/pi-coding-agent", "0.54.0", "pi_rpc", DIGEST_CUSTOM_V1),
            build("team", "@team/agent", "1.0.0", "pi_rpc", "sha256:" + "3" * 64),
            build(
                "claude",
                "@anthropic-ai/claude-code",
                "1.0.24",
                "anthropic_claude",
                "sha256:" + "1" * 64,
            ),
            build("codex", "@openai/codex", "0.19.0", "openai_codex", "sha256:" + "2" * 64),
        ],
    )


def _setup_app(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    *,
    stale_seconds: int = 3600,
) -> tuple[Any, Settings, Path, FakeRunnerVerifier, FakeModelProber]:
    base_settings, db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
            "model_capability_stale_seconds": stale_seconds,
            "chat_sandbox": runner_catalog(),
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

    verifier = FakeRunnerVerifier()
    prober = FakeModelProber()
    app = create_app(settings)
    app.state.agent_runner_verifier = verifier
    app.state.model_capability_prober = prober
    return app, settings, db_path, verifier, prober


def test_admin_runner_and_probe_endpoints_reject_non_platform_admin(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """S13-A1: maintainer & user get 403 on all runner and probe routes."""
    app, settings, _, _, _ = _setup_app(migrated_settings_factory)
    maint_h = _seed_user(settings, user_id="usr_maint", username="maint", role_id="maintainer")
    user_h = _seed_user(settings, user_id="usr_user", username="member", role_id="user")

    with TestClient(app) as client:
        for headers in (maint_h, user_h):
            for method, path, body in [
                ("GET", "/api/v1/admin/agent-runners", None),
                (
                    "POST",
                    "/api/v1/admin/agent-runners",
                    {
                        "agent_id": "custom-pi",
                        "display_name": "Custom",
                        "npm_package": "@acme/custom-agent",
                        "pinned_version": "0.1.0",
                        "protocol_family": "pi_rpc",
                    },
                ),
                (
                    "PATCH",
                    "/api/v1/admin/agent-runners/pi",
                    {"expected_version": 1, "enabled": True},
                ),
                (
                    "POST",
                    "/api/v1/admin/agent-runners/pi/verify",
                    {"candidate_image_digest": DIGEST_PI_V1},
                ),
                ("GET", "/api/v1/admin/litellm/models/capabilities", None),
                (
                    "POST",
                    "/api/v1/admin/litellm/models/deepseek-v4.1-flash/probe",
                    {"explicit_authorized": True},
                ),
            ]:
                resp = client.request(method, path, headers=headers, json=body)
                assert resp.status_code == 403, (method, path, resp.status_code)
                assert resp.json()["code"] == "IAM_PERMISSION_DENIED"


def test_pi_runner_requires_startup_handshake_and_preserves_active_on_failed_upgrade(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """L10: pi becomes selectable only after startup+handshake; bad upgrade keeps active version."""
    app, settings, db_path, verifier, _ = _setup_app(migrated_settings_factory)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login.status_code == 200
        admin_h = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        # 1. Seeded pi starts unverified & NOT selectable; claude/codex disabled & unverified
        listed = client.get("/api/v1/admin/agent-runners", headers=admin_h)
        assert listed.status_code == 200
        by_id = {r["agent_id"]: r for r in listed.json()["data"]["items"]}
        assert by_id["pi"]["readiness_status"] == "unverified"
        assert by_id["pi"]["handshake_verified"] is False
        assert by_id["pi"]["selectable"] is False
        assert by_id["pi"]["active_version"] is None
        assert listed.json()["data"]["selectable_count"] == 0

        # Missing image digest is rejected cleanly
        missing_digest = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={"expected_version": 1},
        )
        assert missing_digest.status_code == 422

        # 2. Failed handshake verification keeps selectable=False
        verifier.next_result = RunnerVerificationResult(
            ok=False,
            status="failed",
            startup_ok=True,
            handshake_ok=False,
            protocol_capabilities={},
            latency_ms=25,
            diagnostic="RPC initialize frame timed out",
        )
        fail_v = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={"candidate_image_digest": DIGEST_PI_V1},
        )
        assert fail_v.status_code == 200
        assert fail_v.json()["data"]["verification_status"] == "failed"
        assert fail_v.json()["data"]["runner"]["selectable"] is False
        assert fail_v.json()["data"]["runner"]["active_version"] is None

        # 3. Successful startup & handshake promotes pi to active & selectable
        ok_v = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={"candidate_image_digest": DIGEST_PI_V1},
        )
        assert ok_v.status_code == 200
        pi_ready = ok_v.json()["data"]["runner"]
        assert pi_ready["selectable"] is True
        assert pi_ready["readiness_status"] == "ready"
        assert pi_ready["handshake_verified"] is True
        assert pi_ready["active_version"] == "0.52.3"
        assert pi_ready["active_image_digest"] == DIGEST_PI_V1
        assert pi_ready["protocol_capabilities"]["mcp_http"] is True
        assert pi_ready["last_verified_at_utc"] is not None

        # 4. Reject arbitrary shell commands / latest tags / bad package names
        bad_cmd = client.post(
            "/api/v1/admin/agent-runners",
            headers=admin_h,
            json={
                "agent_id": "evil-runner",
                "display_name": "Evil",
                "npm_package": "@acme/agent",
                "pinned_version": "0.1.0",
                "protocol_family": "pi_rpc",
                "npm_command": "rm -rf /",
            },
        )
        assert bad_cmd.status_code == 422

        bad_ver = client.post(
            "/api/v1/admin/agent-runners",
            headers=admin_h,
            json={
                "agent_id": "latest-runner",
                "display_name": "Latest",
                "npm_package": "@acme/agent",
                "pinned_version": "latest",
                "protocol_family": "pi_rpc",
            },
        )
        assert bad_ver.status_code == 422

        bad_pkg = client.post(
            "/api/v1/admin/agent-runners",
            headers=admin_h,
            json={
                "agent_id": "shell-runner",
                "display_name": "Shell",
                "npm_package": "@acme/agent; curl http://evil",
                "pinned_version": "0.1.0",
                "protocol_family": "pi_rpc",
            },
        )
        assert bad_pkg.status_code == 422

        # 5. Stage candidate upgrade -> timeout/failure MUST keep active 0.52.3 & selectable=True!
        verifier.next_result = RunnerVerificationResult(
            ok=False,
            status="unknown",
            startup_ok=False,
            handshake_ok=False,
            protocol_capabilities={},
            latency_ms=5001,
            diagnostic="Container startup timed out with sk-secret-999",
        )
        bad_up = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={
                "expected_version": pi_ready["version"],
                "candidate_version": "0.53.0",
                "candidate_image_digest": DIGEST_PI_V2_BAD,
            },
        )
        assert bad_up.status_code == 200
        up_data = bad_up.json()["data"]
        assert up_data["verification_status"] == "unknown"
        assert up_data["runner"]["active_version"] == "0.52.3"
        assert up_data["runner"]["active_image_digest"] == DIGEST_PI_V1
        assert up_data["runner"]["selectable"] is True
        assert up_data["runner"]["candidate_status"] == "unknown"
        assert "sk-secret-999" not in bad_up.text

        # Stale expected_version returns 409 conflict
        stale_patch = client.patch(
            "/api/v1/admin/agent-runners/pi",
            headers=admin_h,
            json={"expected_version": 1, "enabled": False},
        )
        assert stale_patch.status_code == 409
        assert stale_patch.json()["code"] == "CONFIG_VERSION_CONFLICT"

        # Valid upgrade records rollback target (0.52.3) and new active version (0.53.1)
        cur_v = up_data["runner"]["version"]
        good_up = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={
                "expected_version": cur_v,
                "candidate_version": "0.53.1",
                "candidate_image_digest": DIGEST_PI_V2_GOOD,
            },
        )
        assert good_up.status_code == 200
        upgraded = good_up.json()["data"]["runner"]
        assert upgraded["active_version"] == "0.53.1"
        assert upgraded["rollback_version"] == "0.52.3"
        assert upgraded["rollback_image_digest"] == DIGEST_PI_V1

        # Concurrent config edit while verification is in flight -> stale_ignored=True
        def concurrent_disable() -> None:
            client.patch(
                "/api/v1/admin/agent-runners/pi",
                headers=admin_h,
                json={"expected_version": upgraded["version"] + 1, "enabled": False},
            )

        verifier.on_call = concurrent_disable
        late_v = client.post(
            "/api/v1/admin/agent-runners/pi/verify",
            headers=admin_h,
            json={
                "expected_version": upgraded["version"],
                "candidate_version": "0.54.0",
                "candidate_image_digest": DIGEST_CUSTOM_V1,
            },
        )
        assert late_v.status_code == 200
        assert late_v.json()["data"]["stale_ignored"] is True
        assert late_v.json()["data"]["runner"]["enabled"] is False
        assert late_v.json()["data"]["runner"]["selectable"] is False
        assert late_v.json()["data"]["runner"]["active_version"] == "0.53.1"

    # Helper confirms disabled runner is excluded from selectable ready runners
    engine = create_db_engine(settings.database_url)
    try:
        ready_runners, _ = list_ready_runners_and_capabilities(engine, settings)
        assert ready_runners == []
    finally:
        engine.dispose()

    # Check DB never recorded raw sk-secret-999
    with sqlite3.connect(db_path) as conn:
        diags = conn.execute("SELECT last_diagnostic FROM agent_runners").fetchall()
        assert all("sk-secret-999" not in str(row[0] or "") for row in diags)


def test_model_probe_uses_personal_sk_only_handles_timeout_and_blocks_late_overwrite(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Probe uses personal SK only, marks timeouts unknown, and blocks late overwrites."""
    app, settings, db_path, _, prober = _setup_app(migrated_settings_factory, stale_seconds=60)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        )
        assert login.status_code == 200
        admin_h = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        # Bind Platform SK only -> probing MUST fail with 412 (no fallback to Platform SK!)
        bind_plat = client.put(
            "/api/v1/admin/platform-sk",
            headers=admin_h,
            json={
                "base_url": "https://litellm-gateway.internal.corp/v1",
                "api_key": PLAT_LITELLM_SECRET,
                "secret_action": "replace",
                "default_distill_model": "claude-sonnet-4",
                "expected_version": 1,
            },
        )
        assert bind_plat.status_code == 200

        no_personal = client.post(
            "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
            headers=admin_h,
            json={"explicit_authorized": True},
        )
        assert no_personal.status_code == 412
        assert prober.calls == []

        # Bind admin's personal LiteLLM SK
        bind_me = client.put(
            "/api/v1/me/credentials/litellm-sk",
            headers=admin_h,
            json={"api_key": PERSONAL_LITELLM_SECRET},
        )
        assert bind_me.status_code == 200

        # Explicit authorization must be true
        unauth_probe = client.post(
            "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
            headers=admin_h,
            json={"explicit_authorized": False},
        )
        assert unauth_probe.status_code == 422
        assert unauth_probe.json()["code"] == "PROBE_AUTHORIZATION_REQUIRED"

        # 1. Valid probe stores capabilities, timestamp, config version using personal SK
        ok_probe = client.post(
            "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
            headers=admin_h,
            json={"explicit_authorized": True, "expected_config_version": 2},
        )
        assert ok_probe.status_code == 200
        pdata = ok_probe.json()["data"]
        assert pdata["persisted"] is True
        assert pdata["stale_ignored"] is False
        assert pdata["vision_status"] == "supported"
        assert pdata["thinking_status"] == "supported"
        assert pdata["thinking_levels"] == ["off", "low", "medium", "high"]
        assert pdata["snapshot"]["gateway_config_version"] == 2
        assert pdata["snapshot"]["snapshot_stale"] is False
        assert prober.calls[-1]["api_key"] == PERSONAL_LITELLM_SECRET
        assert prober.calls[-1]["model_id"] == "deepseek-v4.1-flash#claude"
        assert PERSONAL_LITELLM_SECRET not in ok_probe.text

        # Personal credentials remain completely unchanged
        me_creds = client.get("/api/v1/me/credentials", headers=admin_h)
        assert me_creds.status_code == 200
        assert me_creds.json()["data"]["litellm_sk_bound"] is True

        # 2. Timeout probe sets unknown & scrubs accidental echoed secret
        prober.next_result = ModelProbeResult(
            vision_status="unknown",
            thinking_status="unknown",
            thinking_levels=[],
            probe_status="timeout",
            latency_ms=8005,
            diagnostic=f"Timeout calling model with Bearer {PERSONAL_LITELLM_SECRET}",
        )
        timeout_probe = client.post(
            "/api/v1/admin/litellm/models/slow-reasoning-model/probe",
            headers=admin_h,
            json={"explicit_authorized": True},
        )
        assert timeout_probe.status_code == 200
        tdata = timeout_probe.json()["data"]
        assert tdata["probe_status"] == "timeout"
        assert tdata["vision_status"] == "unknown"
        assert tdata["thinking_status"] == "unknown"
        assert tdata["thinking_levels"] == []
        assert PERSONAL_LITELLM_SECRET not in timeout_probe.text
        assert "[REDACTED]" in str(tdata["diagnostic"])

        # 3. Late result while PlatformModelConfig increments -> stale_ignored=True, NOT persisted!
        def bump_platform_config() -> None:
            client.put(
                "/api/v1/admin/platform-sk",
                headers=admin_h,
                json={
                    "base_url": "https://litellm-gateway.internal.corp/v1",
                    "secret_action": "keep",
                    "default_distill_model": "claude-opus-4",
                    "expected_version": 2,
                },
            )

        prober.on_call = bump_platform_config
        prober.next_result = ModelProbeResult(
            vision_status="unsupported",
            thinking_status="unsupported",
            thinking_levels=["off"],
            probe_status="ok",
            latency_ms=200,
        )
        late_probe = client.post(
            "/api/v1/admin/litellm/models/deepseek-v4.1-flash%23claude/probe",
            headers=admin_h,
            json={"explicit_authorized": True},
        )
        assert late_probe.status_code == 200
        ldata = late_probe.json()["data"]
        assert ldata["stale_ignored"] is True
        assert ldata["persisted"] is False
        # Existing v2 snapshot must NOT be overwritten by late unsupported result!
        assert ldata["snapshot"]["vision_status"] == "supported"
        assert ldata["snapshot"]["thinking_status"] == "supported"
        # Existing snapshot is now flagged stale due to config_version_changed (v2 -> v3)
        assert ldata["snapshot"]["snapshot_stale"] is True
        assert ldata["snapshot"]["stale_reason"] == "config_version_changed"

    # Confirm zero raw secrets persisted in SQLite snapshots or audit logs
    with sqlite3.connect(db_path) as conn:
        for table, col in [
            ("model_capability_snapshots", "diagnostic"),
            ("auth_audit_logs", "reason_code"),
        ]:
            rows = conn.execute(f"SELECT {col} FROM {table}").fetchall()
            for r in rows:
                assert PERSONAL_LITELLM_SECRET not in str(r[0] or "")
                assert PLAT_LITELLM_SECRET not in str(r[0] or "")


def test_http_runner_verifier_and_litellm_prober_against_local_servers() -> None:
    """Exercise HttpAgentRunnerVerifier & HttpLiteLlmModelProber against real local HTTP servers."""
    seen_payloads: list[dict[str, Any]] = []
    seen_auth: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw) if raw else {}
            if self.path == "/verify":
                if body.get("pinned_version") == "0.99.0":
                    time.sleep(0.25)
                resp = json.dumps(
                    {
                        "startup_ok": True,
                        "handshake_ok": True,
                        "protocol_capabilities": {"streaming": True, "cancel": True},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)
                return

            if self.path == "/v1/chat/completions":
                seen_payloads.append(body)
                seen_auth.append(self.headers.get("Authorization", ""))
                model = str(body.get("model", ""))
                if model == "timeout-model":
                    time.sleep(0.25)
                    return
                msgs = body.get("messages", [])
                content = msgs[0].get("content") if msgs else ""
                is_vision = isinstance(content, list)
                reasoning = body.get("reasoning_effort")
                if is_vision:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"vision unsupported sk-leak-123456"}')
                    return
                if reasoning in {"medium", "high"}:
                    self.send_response(422)
                    self.end_headers()
                    self.wfile.write(b'{"error":"reasoning level unsupported"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"OK"}}]}')
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ARG002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # Unconfigured verifier returns failed (never fakes ready)
        unconf = HttpAgentRunnerVerifier(verify_url=None)
        u_res = unconf.verify_runner(
            agent_id="pi",
            npm_package="@mariozechner/pi-coding-agent",
            pinned_version="0.52.3",
            protocol_family="pi_rpc",
            image_digest=DIGEST_PI_V1,
        )
        assert u_res.ok is False and u_res.status == "failed"

        verifier = HttpAgentRunnerVerifier(
            verify_url=f"http://127.0.0.1:{port}/verify",
            timeout_seconds=0.1,
        )
        ok_v = verifier.verify_runner(
            agent_id="pi",
            npm_package="@mariozechner/pi-coding-agent",
            pinned_version="0.52.3",
            protocol_family="pi_rpc",
            image_digest=DIGEST_PI_V1,
        )
        assert ok_v.ok is True and ok_v.status == "ready"
        assert ok_v.protocol_capabilities["cancel"] is True

        to_v = verifier.verify_runner(
            agent_id="pi",
            npm_package="@mariozechner/pi-coding-agent",
            pinned_version="0.99.0",
            protocol_family="pi_rpc",
            image_digest=DIGEST_PI_V2_BAD,
        )
        assert to_v.ok is False and to_v.status == "unknown"

        prober = HttpLiteLlmModelProber(timeout_seconds=0.1)
        m_res = prober.probe_model(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-real-local-key",
            model_id="text-low-think-model",
        )
        assert m_res.vision_status == "unsupported"
        assert m_res.thinking_status == "supported"
        assert m_res.thinking_levels == ["off", "low"]
        assert m_res.probe_status == "ok"
        assert "sk-leak-123456" not in str(m_res.diagnostic or "")
        assert seen_auth[0] == "Bearer sk-real-local-key"
        # Verify fixed non-sensitive probe fixtures were sent
        vision_msg = seen_payloads[0]["messages"][0]["content"]
        assert vision_msg[1]["image_url"]["url"] == SAFE_VISION_PNG_DATA_URL
        assert seen_payloads[1]["messages"][0]["content"] == SAFE_THINKING_PROMPT

        to_m = prober.probe_model(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-real-local-key",
            model_id="timeout-model",
        )
        assert to_m.probe_status == "timeout"
        assert to_m.vision_status == "unknown"
        assert to_m.thinking_status == "unknown"
        assert to_m.thinking_levels == []
    finally:
        server.shutdown()
        server.server_close()
