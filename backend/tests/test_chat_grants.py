"""Run-scoped authority at the MCP and personal model boundaries."""

import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from test_agent_runners_and_probes import _seed_user
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC, bind, choose

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.grants import issue, verify
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.models import AuthSession, IamRole
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.projects.models import Project

ENDPOINT = "/internal/chat/projects/kb_gamma/runs/r1/model/v1/chat/completions"
BODY = {"model": KB["model_id"], "stream": True, "messages": [{"role": "user", "content": "你好"}]}


def test_model_proxy_requires_a_single_bearer_grant(chat):
    client, _ = chat
    jwt = client.headers.pop("Authorization")
    for value in (None, "", "null", "Basic abc", "Bearer ", "Bearer null", jwt):
        headers = {} if value is None else {"Authorization": value}
        assert client.post(ENDPOINT, headers=headers, json=BODY).status_code == 401


def start(chat):
    client, settings = chat
    factory = create_session_factory(client.app.state.engine)
    sid = data(client.post(API, json=KB))["session_id"]
    actor = resolve_authenticated_session(
        client.app.state.engine, settings, client.headers["Authorization"].split()[1]
    )
    now = datetime.now(UTC)
    with factory.begin() as db:
        run = ChatRun(
            **KB,
            run_id="r1",
            session_id=sid,
            active_slot=sid,
            login_session_id=actor.session_id,
            user_id=actor.user.user_id,
            message_id="m1",
            client_request_id="c1",
            fingerprint="first",
            content="你好",
            release_id="v1",
            backend="postgresql",
            status="running",
            created_at=now,
            expires_at=now + timedelta(minutes=5),
            search_done=True,
        )
        mcp = issue(run, "mcp")
        model = issue(run, "model")
        assert mcp and model and mcp != model
        assert mcp != run.mcp_hash and model != run.model_hash
        db.add(run)
    return factory, mcp, model


def test_only_current_grant_for_audience_project_and_run_is_live(chat):
    factory, mcp, model = start(chat)
    with factory.begin() as db:
        for token, audience in ((mcp, "mcp"), (model, "model")):
            run = verify(db, token, audience, "kb_gamma", "r1")
            assert run.release_id == "v1"
            for wrong in (
                (token, audience, "dw_alpha", "r1"),
                (token, audience, "kb_gamma", "r2"),
                (token, "unknown", "kb_gamma", "r1"),
                (model if token == mcp else mcp, audience, "kb_gamma", "r1"),
            ):
                with pytest.raises(AppError):
                    verify(db, *wrong)
        renewed = issue(run, "model")
    with factory() as db:
        with pytest.raises(AppError):
            verify(db, model, "model", "kb_gamma", "r1")
        assert verify(db, renewed, "model", "kb_gamma", "r1").run_id == "r1"


def test_rechecks_login_owner_project_permission_and_run_state(chat):
    factory, mcp, model = start(chat)
    _seed_user(chat[1], user_id="usr_other", username="other", role_id="admin")
    with factory() as db:
        run = db.get(ChatRun, "r1")
        for kind, key, value in (
            (ChatRun, "status", "stopped"),
            (ChatRun, "active_slot", None),
            (ChatRun, "search_done", False),
            (ChatSession, "lifecycle", "archived"),
            (ChatSession, "owner_user_id", "usr_other"),
            (ChatSession, "model_id", "another"),
            (ChatSession, "agent_runner", "codex"),
            (ChatSession, "thinking_level", "high"),
            (ChatRun, "release_id", "new"),
            (Project, "status", "archived"),
            (IamRole, "enabled", False),
            (AuthSession, "revoked_at", datetime.now(UTC)),
        ):
            row = db.get(
                kind,
                {
                    ChatRun: "r1",
                    ChatSession: run.session_id,
                    Project: "kb_gamma",
                    IamRole: "admin",
                    AuthSession: run.login_session_id,
                }[kind],
            )
            setattr(row, key, value)
            db.flush()
            with pytest.raises(AppError):
                verify(db, model, "model", "kb_gamma", "r1")
            if key == "search_done":
                assert verify(db, mcp, "mcp", "kb_gamma", "r1")
            else:
                with pytest.raises(AppError):
                    verify(db, mcp, "mcp", "kb_gamma", "r1")
            db.rollback()
        run.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        expired = issue(run, "mcp")
        db.flush()
        with pytest.raises(AppError):
            verify(db, expired, "mcp", "kb_gamma", "r1")


@pytest.fixture
def gateway(chat):
    client, settings = chat
    calls = []

    class Handler(BaseHTTPRequestHandler):
        status = 200
        echo = False
        before_chunk = None

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"], body))
            self.send_response(self.status)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Private", PERSONAL_LITELLM_SECRET)
            self.end_headers()
            if self.before_chunk:
                self.before_chunk()
            chunk = {
                "choices": [{"index": 0, "delta": {"content": "你好"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 5},
                "private": PERSONAL_LITELLM_SECRET,
            }
            if self.echo:
                for text in (PERSONAL_LITELLM_SECRET[:4], PERSONAL_LITELLM_SECRET[4:]):
                    chunk["choices"][0]["delta"]["content"] = text
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            if self.status != 200:
                chunk = {"error": PERSONAL_LITELLM_SECRET}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever)
        thread.start()
        try:
            settings.default_litellm_base_url = f"http://127.0.0.1:{http.server_port}/v1"
            bind(client)
            data(client.post(SYNC))
            yield calls, Handler
        finally:
            http.shutdown()
            thread.join()


def test_only_bound_personal_key_reaches_gateway_and_only_openai_chunks_return(chat, gateway):
    calls, handler = gateway
    client, _ = chat
    _, mcp, model = start(chat)
    headers = {"Authorization": "Bearer " + model}
    assert (
        client.post(ENDPOINT, headers={"Authorization": "Bearer " + mcp}, json=BODY).status_code
        == 401
    )
    duplicate = [("Authorization", "Bearer " + model), ("Authorization", "Bearer " + mcp)]
    assert client.post(ENDPOINT, headers=duplicate, json=BODY).status_code == 401
    result = client.post(ENDPOINT, headers=headers, json=BODY)
    assert result.status_code == 200 and "你好" in result.text and "[DONE]" in result.text
    assert "total_tokens" in result.text
    assert PERSONAL_LITELLM_SECRET not in result.text and "x-private" not in result.headers
    assert calls == [
        (
            "/v1/chat/completions",
            "Bearer " + PERSONAL_LITELLM_SECRET,
            dict(BODY, stream_options={"include_usage": True}),
        )
    ]
    for rejected in [
        dict(model="another"),
        dict(api_base="http://untrusted"),
        dict(stream=False),
        dict(reasoning_effort="high"),
    ]:
        assert client.post(ENDPOINT, headers=headers, json=dict(BODY, **rejected)).status_code in (
            403,
            422,
        )
    assert len(calls) == 1
    handler.status = 403
    failed = client.post(ENDPOINT, headers=headers, json=BODY)
    assert failed.status_code == 502 and PERSONAL_LITELLM_SECRET not in failed.text
    data(choose(client, "pi", []))
    assert client.post(ENDPOINT, headers=headers, json=BODY).status_code in (403, 422)
    data(client.delete(KEY))
    assert client.post(ENDPOINT, headers=headers, json=BODY).status_code == 412
    assert len(calls) == 2


def test_pi_text_only_blocks_are_allowed_but_remote_images_are_not(chat, gateway):
    client, _ = chat
    _, _, model = start(chat)
    headers = {"Authorization": "Bearer " + model}
    for block, status in (
        ({"type": "text", "text": "你好"}, 200),
        ({"type": "image_url", "image_url": {"url": "http://outside.invalid"}}, 422),
    ):
        payload = dict(
            BODY,
            max_tokens=1024,
            messages=[
                {"role": "system", "content": "简短回答"},
                {"role": "user", "content": [block]},
            ],
        )
        assert client.post(ENDPOINT, headers=headers, json=payload).status_code == status
    assert len(gateway[0]) == 1


def test_gateway_cannot_echo_a_key_across_two_content_deltas(chat, gateway):
    client, _ = chat
    _, _, model = start(chat)
    gateway[1].echo = True
    response = client.post(ENDPOINT, headers={"Authorization": "Bearer " + model}, json=BODY)
    assert "Model stream interrupted" in response.text
    assert PERSONAL_LITELLM_SECRET[4:] not in response.text


def test_logout_during_personal_catalog_load_prevents_billable_call(chat, gateway, monkeypatch):
    from semantica_agent.modules.chat import grants

    client, _ = chat
    factory, _, model = start(chat)
    load = grants.personal_models

    def logout_during_load(*args, **kwargs):
        pool = load(*args, **kwargs)
        with factory.begin() as db:
            login_id = db.get(ChatRun, "r1").login_session_id
            db.get(AuthSession, login_id).revoked_at = datetime.now(UTC)
        return pool

    monkeypatch.setattr(grants, "personal_models", logout_during_load)
    result = client.post(ENDPOINT, headers={"Authorization": "Bearer " + model}, json=BODY)
    assert result.status_code == 401
    assert gateway[0] == []


@pytest.mark.parametrize("revocation", ["stop", "role", "unbind"])
def test_revocation_while_waiting_for_gateway_blocks_late_data(chat, gateway, revocation):
    client, _ = chat
    factory, _, model = start(chat)
    revoked = []

    def revoke():
        if revocation == "unbind":
            data(client.delete(KEY))
            revoked.append(revocation)
            return
        with factory.begin() as db:
            if revocation == "stop":
                db.get(ChatRun, "r1").status = "cancelled"
            else:
                db.get(IamRole, "admin").enabled = False
        revoked.append(revocation)

    gateway[1].before_chunk = staticmethod(revoke)
    result = client.post(ENDPOINT, headers={"Authorization": "Bearer " + model}, json=BODY)
    assert revoked == [revocation]
    assert "你好" not in result.text and "[DONE]" not in result.text
    assert "Model stream interrupted" in result.text
