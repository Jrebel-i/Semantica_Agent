"""Run-scoped authority at the MCP and personal model boundaries."""

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from test_agent_runners_and_probes import PLAT_LITELLM_SECRET, _seed_user
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC, bind, choose

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.grants import issue, verify
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.models import AuthSession, IamRole
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.operations.probing import ModelProbeResult
from semantica_agent.modules.projects.models import Project

PROBE = f"/api/v1/admin/litellm/models/{KB['model_id']}/probe"
PNG_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
ENDPOINT = "/internal/chat/projects/kb_gamma/runs/r1/model/v1/chat/completions"
BODY = {"model": KB["model_id"], "stream": True, "messages": [{"role": "user", "content": "你好"}]}


@pytest.fixture(autouse=True)
def _isolate_chat_timeout_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SEMANTICA_CHAT_MODEL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.chdir(tmp_path)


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
        # A write outside this session's identity map must be visible on the next read.
        for ready in (False, True):
            db.execute(
                ChatRun.__table__.update().where(ChatRun.run_id == "r1").values(search_done=ready)
            )
            assert verify(db, mcp, "mcp", "kb_gamma", "r1").search_done is ready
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
            (ChatRun, "runner_build", {"image_digest": "changed"}),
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


def image_run(chat):
    client, settings = chat
    data(
        client.put(
            "/api/v1/admin/platform-sk",
            json={
                "base_url": settings.default_litellm_base_url,
                "api_key": PLAT_LITELLM_SECRET,
                "secret_action": "replace",
                "default_distill_model": "qwen-plus",
                "expected_version": 1,
            },
        )
    )
    data(client.post(PROBE, json={"explicit_authorized": True}))
    factory, _, _ = start(chat)
    png = base64.b64decode(PNG_URL.split(",")[1])
    with factory.begin() as db:
        run = db.get(ChatRun, "r1")
        run.context_manifest = {
            "attachments": [
                {
                    "attachment_id": "png1",
                    "filename": "example.png",
                    "media_type": "image/png",
                    "size_bytes": len(png),
                    "sha256": hashlib.sha256(png).hexdigest(),
                }
            ],
            "skills": [],
        }
        model = issue(run, "model")
    return {"Authorization": "Bearer " + model}


def test_membership_revoked_after_gateway_request_blocks_frames(chat, gateway):
    from semantica_agent.modules.projects.models import ProjectMember

    client, _ = chat
    factory, _, token = start(chat)
    now = datetime.now(UTC)
    with factory.begin() as db:
        uid = db.get(ChatRun, "r1").user_id
        db.get(IamRole, "admin").permissions_json = json.dumps(["ask:chat", "personal:workspace"])
        db.merge(
            ProjectMember(
                project_id="kb_gamma", user_id=uid, role_id="admin", created_at=now, updated_at=now
            )
        )

    def revoke():
        with factory.begin() as db:
            db.delete(db.get(ProjectMember, ("kb_gamma", uid)))

    gateway[1].before_chunk = staticmethod(revoke)
    result = client.post(ENDPOINT, headers={"Authorization": "Bearer " + token}, json=BODY)
    assert len(gateway[0]) == 1
    assert "Model stream interrupted" in result.text
    assert "你好" not in result.text and "[DONE]" not in result.text


@pytest.mark.parametrize("value", ["0", "-1", "301", "1.5", "invalid"])
def test_model_timeout_must_be_valid_at_startup(monkeypatch, value):
    from pydantic import ValidationError

    from semantica_agent.config import Settings

    monkeypatch.setenv("SEMANTICA_CHAT_MODEL_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError, match="chat_model_timeout_seconds"):
        Settings(_env_file=None)


def test_gateway_passes_only_enabled_thinking_levels(chat, gateway, monkeypatch, tmp_path):
    from semantica_agent.config import Settings
    from semantica_agent.modules.chat import grants

    connection = grants.HTTPConnection
    timeouts = []

    def connect(*args, timeout):
        timeouts.append(timeout)
        return connection(*args, timeout=timeout)

    monkeypatch.setattr(grants, "HTTPConnection", connect)
    monkeypatch.delenv("SEMANTICA_CHAT_MODEL_TIMEOUT_SECONDS", raising=False)
    client, _ = chat
    env = tmp_path / ".env"
    env.write_text("SEMANTICA_CHAT_MODEL_TIMEOUT_SECONDS=45\n")
    configured = Settings(_env_file=env).chat_model_timeout_seconds
    assert configured == 45
    image_run(chat)  # Probe the model so all four levels are selectable.
    factory = create_session_factory(client.app.state.engine)
    for level in ("off", "low", "medium", "high", None, ""):
        with factory.begin() as db:
            run = db.get(ChatRun, "r1")
            run.thinking_level = db.get(ChatSession, run.session_id).thinking_level = level
            run.context_manifest = {}
            token = issue(run, "model")
        result = client.post(ENDPOINT, headers={"Authorization": "Bearer " + token}, json=BODY)
        assert "[DONE]" in result.text, result.text
        assert timeouts[-1] == (120 if level == "off" else 45)
        monkeypatch.setattr(client.app.state.settings, "chat_model_timeout_seconds", configured)
        body = gateway[0][-1][2]
        if level in ("low", "medium", "high"):
            assert body["reasoning_effort"] == level
        else:
            assert "reasoning_effort" not in body


def test_gateway_rechecks_each_frame_in_one_statement(chat, gateway):
    from sqlalchemy import event

    client, _ = chat
    _, _, token = start(chat)
    reads = []
    engine = client.app.state.engine

    def count(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    gateway[1].before_chunk = staticmethod(
        lambda: event.listen(engine, "before_cursor_execute", count)
    )
    try:
        result = client.post(ENDPOINT, headers={"Authorization": "Bearer " + token}, json=BODY)
        assert "[DONE]" in result.text
        assert len(reads) == 2  # One content delta and one DONE marker.
    finally:
        event.remove(engine, "before_cursor_execute", count)


def image_request(*urls, role="user"):
    blocks = [{"type": "text", "text": "这是什么？"}]
    blocks.extend({"type": "image_url", "image_url": {"url": url}} for url in urls)
    return dict(BODY, messages=[{"role": role, "content": blocks}])


def test_only_selected_png_reaches_vision_model(chat, gateway):
    headers = image_run(chat)
    client, _ = chat
    payload = image_request(PNG_URL)
    result = client.post(ENDPOINT, json=payload, headers=headers)
    assert result.status_code == 200, result.text
    assert gateway[0][0][1] == "Bearer " + PERSONAL_LITELLM_SECRET
    assert gateway[0][0][2]["messages"] == payload["messages"]


def test_reject_changed_missing_repeated_or_remote_images_before_gateway(chat, gateway):
    client, _ = chat
    headers = image_run(chat)
    png = PNG_URL
    for payload in (
        image_request(png.replace("AAAA", "AAAB", 1)),
        image_request(),
        image_request(png, png),
        image_request(png, role="system"),
        image_request("https://outside.invalid/picture.png"),
        image_request(png.replace("image/png", "image/jpeg")),
        image_request(png[:-2] + "!="),
        image_request(png[:-2] + "J="),
        image_request(png + "\n"),
    ):
        rejected = client.post(ENDPOINT, json=payload, headers=headers)
        assert rejected.status_code == 422
        assert png not in rejected.text
    assert not gateway[0]


def test_vision_revoked_after_grant_blocks_previously_selected_image(chat, gateway):
    client, _ = chat
    headers = image_run(chat)
    client.app.state.model_capability_prober.next_result = ModelProbeResult(
        vision_status="unsupported",
        thinking_status="unknown",
        thinking_levels=[],
        probe_status="partial",
        latency_ms=20,
        diagnostic=None,
    )
    probe = data(client.post(PROBE, json={"explicit_authorized": True}))
    assert probe["vision_status"] == "unsupported"
    result = client.post(ENDPOINT, json=image_request(PNG_URL), headers=headers)
    assert result.status_code == 422 and result.json()["code"] == "CHAT_VISION_REQUIRED"
    assert not gateway[0]


def test_replacing_turn_context_invalidates_both_grants(chat):
    factory, mcp, model = start(chat)
    with factory.begin() as db:
        run = db.get(ChatRun, "r1")
        run.context_manifest = {"attachments": [], "skills": [{"name": "other"}]}
    with factory() as db:
        for token, audience in ((mcp, "mcp"), (model, "model")):
            with pytest.raises(AppError):
                verify(db, token, audience, "kb_gamma", "r1")


def test_skill_grant_revoked_even_when_chat_remains_allowed(chat):
    from semantica_agent.modules.iam.authz import require_permission
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.projects.models import ProjectMember

    factory, _, _ = start(chat)
    with factory.begin() as db:
        run = db.get(ChatRun, "r1")
        run.context_manifest = {"skills": [{"name": "personal"}]}
        grants = {a: issue(run, a) for a in ("mcp", "model")}
        db.flush()
        for audience, token in grants.items():
            verify(db, token, audience, "kb_gamma", "r1")
        db.get(IamRole, "admin").permissions_json = json.dumps(["ask:chat"])
        now = datetime.now(UTC)
        db.merge(
            ProjectMember(
                project_id="kb_gamma",
                user_id=run.user_id,
                role_id="admin",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        actor = resolve_job_actor(db, user_id=run.user_id, job_id="r1")
        require_permission(actor, "ask:chat", project_id="kb_gamma")
        for audience, token in grants.items():
            with pytest.raises(AppError):
                verify(db, token, audience, "kb_gamma", "r1")


def test_pi_rpc_wire_options_without_storage_or_tools(chat, gateway):
    client, _ = chat
    _, _, model = start(chat)
    headers = {"Authorization": "Bearer " + model}
    payload = dict(
        BODY,
        store=False,
        tools=[],
        max_completion_tokens=16384,
        stream_options={"include_usage": True},
    )
    for override in (
        dict(store=True),
        dict(store=0),
        dict(tools=[{"type": "function"}]),
        dict(max_tokens=1024),
        dict(max_completion_tokens=0),
        dict(max_completion_tokens=True),
        dict(unsupported=True),
    ):
        assert client.post(ENDPOINT, headers=headers, json=payload | override).status_code == 422
    assert not gateway[0]

    @settings(max_examples=12, deadline=None)
    @given(st.integers(1, 65536), st.sets(st.sampled_from(("store", "tools", "stream_options"))))
    @example(16384, {"store", "tools", "stream_options"})
    def replay(limit, defaults):
        body = dict(BODY, max_completion_tokens=limit, **{k: payload[k] for k in defaults})
        before = len(gateway[0])
        assert client.post(ENDPOINT, headers=headers, json=body).status_code == 200
        assert len(gateway[0]) == before + 1
        expected = dict(BODY, max_tokens=limit, stream_options={"include_usage": True})
        assert gateway[0][-1][2] == expected
        assert (
            client.post(ENDPOINT, headers=headers, json=dict(body, max_tokens=limit)).status_code
            == 422
        )
        assert len(gateway[0]) == before + 1

    replay()
