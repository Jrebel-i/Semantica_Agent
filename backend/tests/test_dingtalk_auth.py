"""Tests for DingTalk Web OAuth2 SSO, state security, corp allowlist, and pending admission."""

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.iam.dingtalk import DingTalkProfile
from semantica_agent.modules.iam.dingtalk_usecases import complete_dingtalk_callback
from semantica_agent.modules.iam.models import DingTalkOAuthState
from semantica_agent.modules.iam.usecases import bootstrap_admin_user


class _MockDingTalkHttpState:
    def __init__(self) -> None:
        self.code_to_profile: dict[str, dict[str, str]] = {}
        self.token_to_code: dict[str, str] = {}
        self.fail_token_exchange = False


@contextmanager
def _running_mock_dingtalk_server() -> Iterator[tuple[str, _MockDingTalkHttpState]]:
    state = _MockDingTalkHttpState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = (format, args)

        def _write_json(self, status: int, body: dict[str, object]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path != "/v1.0/oauth2/userAccessToken" or state.fail_token_exchange:
                self._write_json(502, {"message": "mock_exchange_error"})
                return
            code = str(body.get("code") or "")
            if code not in state.code_to_profile:
                self._write_json(400, {"message": "unknown_code"})
                return
            tok = f"mock_dt_tok_{code}"
            state.token_to_code[tok] = code
            self._write_json(200, {"accessToken": tok, "expireIn": 7200})

        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/v1.0/contact/users/me":
                self._write_json(404, {"message": "not_found"})
                return
            tok = self.headers.get("x-acs-dingtalk-access-token") or ""
            code = state.token_to_code.get(tok)
            if not code or code not in state.code_to_profile:
                self._write_json(401, {"message": "invalid_token"})
                return
            self._write_json(200, state.code_to_profile[code])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _StubDingTalkClient:
    def __init__(self, profiles_by_code: dict[str, DingTalkProfile]) -> None:
        self._profiles = profiles_by_code

    def exchange_code_for_profile(
        self,
        *,
        auth_code: str,
        redirect_uri: str,
    ) -> DingTalkProfile:
        _ = redirect_uri
        return self._profiles[auth_code]


def _dingtalk_settings(
    base: Settings,
    *,
    api_base_url: str = "https://api.dingtalk.com",
    allowed_corps: str = "corp_allowed_1",
    ttl: int = 600,
) -> Settings:
    return base.model_copy(
        update={
            "dingtalk_client_id": "dt_client_test_id",
            "dingtalk_client_secret": "dt_super_secret_do_not_leak",
            "dingtalk_redirect_uri": "https://new-staging.example.com/login/callback",
            "dingtalk_allowed_redirect_uris": "https://legacy-app.example.com/login/callback",
            "dingtalk_allowed_corp_ids": allowed_corps,
            "dingtalk_state_ttl_seconds": ttl,
            "dingtalk_oauth_authorize_url": "https://login.dingtalk.com/oauth2/auth",
            "dingtalk_api_base_url": api_base_url,
        }
    )


def test_dingtalk_env_callbacks_and_state_security(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, db_path = migrated_settings_factory()

    # Unconfigured DingTalk returns explicit 503 AUTH_DINGTALK_NOT_CONFIGURED.
    with TestClient(create_app(base_settings)) as unconfigured_client:
        res_unconf = unconfigured_client.get("/api/v1/auth/dingtalk/start")
        assert res_unconf.status_code == 503
        assert res_unconf.json()["code"] == "AUTH_DINGTALK_NOT_CONFIGURED"

    settings = _dingtalk_settings(base_settings)
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.dingtalk_client = _StubDingTalkClient(
            {
                "code_ok": DingTalkProfile(
                    union_id="union_ok_1",
                    open_id="open_ok_1",
                    corp_id="corp_allowed_1",
                    display_name="合法企业成员",
                ),
                "code_foreign": DingTalkProfile(
                    union_id="union_foreign_9",
                    open_id="open_foreign_9",
                    corp_id="corp_foreign_99",
                    display_name="外部企业用户",
                ),
            }
        )

        # Separate new-environment and legacy-environment callbacks both work independently.
        for uri in (
            "https://new-staging.example.com/login/callback",
            "https://legacy-app.example.com/login/callback",
        ):
            r_start = client.get("/api/v1/auth/dingtalk/start", params={"redirect_uri": uri})
            assert r_start.status_code == 200
            auth_url = r_start.json()["data"]["authorize_url"]
            qs = parse_qs(urlparse(auth_url).query)
            assert qs["redirect_uri"] == [uri]
            assert qs["client_id"] == ["dt_client_test_id"]
            assert qs["scope"] == ["openid corpid"]

        # Unregistered callback URI rejected.
        bad_uri = client.get(
            "/api/v1/auth/dingtalk/start",
            params={"redirect_uri": "https://evil.example.com/login/callback"},
        )
        assert bad_uri.status_code == 422
        assert bad_uri.json()["code"] == "AUTH_DINGTALK_REDIRECT_URI_INVALID"

        # Invalid/unknown state rejected.
        bad_state = client.post(
            "/api/v1/auth/dingtalk/callback",
            json={"auth_code": "code_ok", "state": "nonexistent_state_token"},
        )
        assert bad_state.status_code == 400
        assert bad_state.json()["code"] == "AUTH_DINGTALK_STATE_INVALID"

        # Cross-browser / missing cookie rejected without consuming valid state.
        start_resp = client.get("/api/v1/auth/dingtalk/start")
        valid_state = start_resp.json()["data"]["state"]
        with TestClient(app) as foreign_browser:
            mismatch = foreign_browser.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_ok", "state": valid_state},
            )
            assert mismatch.status_code == 403
            assert mismatch.json()["code"] == "AUTH_DINGTALK_STATE_MISMATCH"

        # Cross-enterprise corpId is rejected; state is atomically consumed so replay fails too.
        corp_denied = client.post(
            "/api/v1/auth/dingtalk/callback",
            json={"auth_code": "code_foreign", "state": valid_state},
        )
        assert corp_denied.status_code == 403
        assert corp_denied.json()["code"] == "AUTH_DINGTALK_CORP_FORBIDDEN"

        replay = client.post(
            "/api/v1/auth/dingtalk/callback",
            json={"auth_code": "code_ok", "state": valid_state},
        )
        assert replay.status_code == 400
        assert replay.json()["code"] == "AUTH_DINGTALK_STATE_REPLAYED"

    # Expired state rejected cleanly.
    start_exp = client.get("/api/v1/auth/dingtalk/start")
    exp_state = start_exp.json()["data"]["state"]
    exp_bind = start_exp.cookies.get("semantica_dt_state_bind")
    engine = create_db_engine(settings.database_url)
    try:
        with TestClient(app) as client2:
            _ = client2
        with app.state.engine.connect() if hasattr(app.state, "engine") else engine.connect():
            pass
        # Verify expired state via usecase directly against DB time beyond expires_at.
        from semantica_agent.modules.iam.dingtalk_usecases import DingTalkCallbackInput

        try:
            complete_dingtalk_callback(
                engine,
                settings,
                _StubDingTalkClient({}),
                DingTalkCallbackInput(auth_code="code_ok", state=exp_state),
                bind_nonce=exp_bind,
                request_id="req_exp",
                now=datetime.now(UTC) + timedelta(seconds=settings.dingtalk_state_ttl_seconds + 10),
            )
            raise AssertionError("Expected expired state to raise AppError")
        except Exception as exc:
            assert getattr(exc, "code", None) == "AUTH_DINGTALK_STATE_EXPIRED"

        with sqlite3.connect(db_path) as conn:
            users_count = conn.execute("SELECT COUNT(*) FROM iam_users").fetchone()[0]
            corp_audits = conn.execute(
                "SELECT COUNT(*) FROM auth_audit_logs "
                "WHERE reason_code = 'AUTH_DINGTALK_CORP_FORBIDDEN'"
            ).fetchone()[0]
            exp_states_left = conn.execute(
                f"SELECT COUNT(*) FROM {DingTalkOAuthState.__tablename__}"
            ).fetchone()[0]
        assert users_count == 0
        assert corp_audits == 1
        assert exp_states_left >= 1
    finally:
        engine.dispose()


def test_dingtalk_first_login_pending_approval_isolation_and_revocation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    base_settings, db_path = migrated_settings_factory()
    engine = create_db_engine(base_settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    with _running_mock_dingtalk_server() as (mock_url, mock_state):
        mock_state.code_to_profile["code_alice_1"] = {
            "unionId": "union_alice_001",
            "openId": "open_alice_001",
            "corpId": "corp_allowed_1",
            "nick": "艾丽斯",
        }
        mock_state.code_to_profile["code_alice_2"] = mock_state.code_to_profile["code_alice_1"]
        mock_state.code_to_profile["code_mgr_1"] = {
            "unionId": "union_mgr_001",
            "openId": "open_mgr_001",
            "corpId": "corp_allowed_1",
            "nick": "甲项目经理",
        }

        settings = _dingtalk_settings(base_settings, api_base_url=mock_url)
        with TestClient(create_app(settings)) as client:
            login = client.post(
                "/api/v1/auth/admin/login",
                json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
            )
            assert login.status_code == 200
            admin_headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

            # Create two isolated projects: proj_alpha & proj_beta.
            for pid, pname in (("proj_alpha", "数仓甲"), ("proj_beta", "数仓乙")):
                assert (
                    client.post(
                        "/api/v1/projects",
                        headers=admin_headers,
                        json={
                            "id": pid,
                            "name": pname,
                            "type": "warehouse",
                            "initial_members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
                        },
                    ).status_code
                    == 201
                )

            # 1. Alice first-time DingTalk login -> registered as `pending` with NO JWT.
            s1 = client.get("/api/v1/auth/dingtalk/start", params={"return_to": "/p/proj_alpha"})
            assert s1.status_code == 200
            cb1 = client.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_alice_1", "state": s1.json()["data"]["state"]},
            )
            assert cb1.status_code == 200
            cb1_data = cb1.json()["data"]
            assert cb1_data["status"] == "pending"
            assert cb1_data["access_token"] is None
            assert cb1_data["user"]["status"] == "pending"
            assert cb1_data["user"]["permissions"] == []
            alice_id = cb1_data["user"]["user_id"]

            # Pending list exposes Alice to grantors with corpId and pending status.
            pending_list = client.get("/api/v1/iam/users?status=pending", headers=admin_headers)
            assert pending_list.status_code == 200
            assert pending_list.json()["data"]["total"] == 1
            assert pending_list.json()["data"]["items"][0]["dingtalk_corp_id"] == "corp_allowed_1"

            # Register a project manager scoped ONLY to `proj_alpha`.
            s_mgr = client.get("/api/v1/auth/dingtalk/start")
            cb_mgr = client.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_mgr_1", "state": s_mgr.json()["data"]["state"]},
            )
            mgr_id = cb_mgr.json()["data"]["user"]["user_id"]
            assert (
                client.post(
                    "/api/v1/iam/dingtalk-grants",
                    headers=admin_headers,
                    json={
                        "user_id": mgr_id,
                        "role_id": "maintainer",
                        "authorized_projects": ["proj_alpha"],
                        "status": "active",
                    },
                ).status_code
                == 200
            )
            s_mgr2 = client.get("/api/v1/auth/dingtalk/start")
            mgr_tok = client.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_mgr_1", "state": s_mgr2.json()["data"]["state"]},
            ).json()["data"]["access_token"]
            mgr_headers = {"Authorization": f"Bearer {mgr_tok}"}

            # Maintainer CANNOT approve Alice into unmanaged `proj_beta`.
            bad_grant = client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=mgr_headers,
                json={
                    "user_id": alice_id,
                    "role_id": "user",
                    "authorized_projects": ["proj_beta"],
                    "status": "active",
                },
            )
            assert bad_grant.status_code == 403
            assert bad_grant.json()["code"] == "IAM_PERMISSION_DENIED"

            # Maintainer approves Alice into `proj_alpha` only.
            ok_grant = client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=mgr_headers,
                json={
                    "user_id": alice_id,
                    "role_id": "user",
                    "authorized_projects": ["proj_alpha"],
                    "status": "active",
                },
            )
            assert ok_grant.status_code == 200
            assert ok_grant.json()["data"]["authorized_projects"] == ["proj_alpha"]

            # 2. Alice logs in again via DingTalk -> active session sees ONLY `proj_alpha`.
            s2 = client.get("/api/v1/auth/dingtalk/start", params={"return_to": "/p/proj_alpha"})
            cb2 = client.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_alice_2", "state": s2.json()["data"]["state"]},
            )
            assert cb2.status_code == 200
            cb2_data = cb2.json()["data"]
            assert cb2_data["status"] == "active"
            assert cb2_data["return_to"] == "/p/proj_alpha"
            alice_jwt = cb2_data["access_token"]
            alice_headers = {"Authorization": f"Bearer {alice_jwt}"}

            sess_res = client.get("/api/v1/auth/session", headers=alice_headers)
            assert sess_res.status_code == 200
            assert [p["project_id"] for p in sess_res.json()["data"]["authorized_projects"]] == [
                "proj_alpha"
            ]

            (summary,) = sess_res.json()["data"]["authorized_projects"]
            assert summary["storage_backend"] == "postgresql"
            assert {"neo4j_db", "milvus_collection"}.isdisjoint(summary)
            proj_list = client.get("/api/v1/projects", headers=alice_headers)
            assert proj_list.status_code == 200
            assert [p["project_id"] for p in proj_list.json()["data"]["items"]] == ["proj_alpha"]

            beta_check = client.get(
                "/api/v1/auth/permissions/check?permission=ask:chat&project_id=proj_beta",
                headers=alice_headers,
            )
            assert beta_check.status_code == 200
            assert beta_check.json()["data"]["allowed"] is False

            # 3. Admin revokes Alice (status -> disabled) -> old JWT immediately rejected.
            revoke_payload = {
                "user_id": alice_id,
                "role_id": "user",
                "authorized_projects": [],
                "status": "disabled",
            }
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "CREATE TRIGGER fail_revocation BEFORE UPDATE OF revoked_at ON auth_sessions "
                    "BEGIN SELECT RAISE(ABORT, 'simulated revocation failure'); END"
                )
            with TestClient(create_app(settings), raise_server_exceptions=False) as failing:
                failed = failing.post(
                    "/api/v1/iam/dingtalk-grants", headers=admin_headers, json=revoke_payload
                )
                assert failed.status_code >= 500
            with sqlite3.connect(db_path) as conn:
                conn.execute("DROP TRIGGER fail_revocation")
            assert client.get("/api/v1/auth/session", headers=alice_headers).status_code == 200
            revoke_res = client.post(
                "/api/v1/iam/dingtalk-grants", headers=admin_headers, json=revoke_payload
            )
            assert revoke_res.status_code == 200

            for endpoint in ("/api/v1/auth/session", "/api/v1/projects"):
                revoked_call = client.get(endpoint, headers=alice_headers)
                assert revoked_call.status_code == 401
                assert revoked_call.json()["code"] == "AUTH_TOKEN_EXPIRED"

            # Only a platform administrator may reverse a platform revocation.
            retry = client.get("/api/v1/auth/dingtalk/start").json()["data"]
            denied = client.post(
                "/api/v1/auth/dingtalk/callback",
                json={"auth_code": "code_alice_2", "state": retry["state"]},
            )
            assert denied.status_code == 403 and denied.json()["code"] == "AUTH_USER_DISABLED"
            for status in ("active", "pending"):
                restore = client.post(
                    "/api/v1/iam/dingtalk-grants",
                    headers=mgr_headers,
                    json=dict(
                        user_id=alice_id,
                        role_id="user",
                        authorized_projects=["proj_alpha"],
                        status=status,
                    ),
                )
                assert restore.status_code == 403
                assert restore.json()["code"] == "IAM_PERMISSION_DENIED"

            # Simulate a pre-upgrade interruption between disabling and session revocation.
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE auth_sessions SET revoked_at=NULL, revoke_reason=NULL WHERE user_id=?",
                    (alice_id,),
                )
            # Even if Alice is re-approved later, the previously revoked JWT remains dead.
            assert (
                client.post(
                    "/api/v1/iam/dingtalk-grants",
                    headers=admin_headers,
                    json={
                        "user_id": alice_id,
                        "role_id": "user",
                        "authorized_projects": ["proj_alpha"],
                        "status": "active",
                    },
                ).status_code
                == 200
            )
            assert client.get("/api/v1/auth/session", headers=alice_headers).status_code == 401

        # Secret and raw credential leak check across SQLite audit logs.
        with sqlite3.connect(db_path) as conn:
            audit_rows = conn.execute(
                "SELECT action, actor_username, session_id, outcome, reason_code "
                "FROM auth_audit_logs"
            ).fetchall()
        serialized_audits = json.dumps(audit_rows)
        for sensitive in (
            "dt_super_secret_do_not_leak",
            "mock_dt_tok_code_alice_1",
            "code_alice_1",
            alice_jwt,
        ):
            assert sensitive not in serialized_audits
