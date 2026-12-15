"""Codex CLI 0.19.0 process and loopback protocol."""

import json
import secrets
from http.client import HTTPMessage

import pytest

from semantica_agent.modules.chat import codex_cli


def test_launch_isolates_identity_and_uses_only_fixed_options(monkeypatch, tmp_path):
    token = secrets.token_urlsafe()
    monkeypatch.setenv("OPENAI_API_KEY", secrets.token_urlsafe())
    marker = "semantica_turn"
    argv, env, data = codex_cli.launch("http://127.0.0.1:34567", token, str(tmp_path), marker)
    assert argv[:2] == ["/opt/agent/bin/codex", "exec"]
    assert "--json" in argv and "read-only" in argv and argv[-1] == "-"
    assert set(env) == {"HOME", "CODEX_HOME", "PATH", "LOCAL_KEY"}
    assert env["HOME"] == env["CODEX_HOME"] == str(tmp_path)
    assert env["LOCAL_KEY"] == token
    assert marker not in str(argv) and token not in str(argv)
    assert data == b"semantica_turn\n"
    with pytest.raises(ValueError):
        codex_cli.launch("http://127.0.0.1:34567", token, str(tmp_path), "--full-auto $(id)")
    for target in ("https://example.org", "http://127.0.0.1:4@host", 'http://127.0.0.1:7"}'):
        with pytest.raises(ValueError):
            codex_cli.launch(target, token, str(tmp_path), marker)


def test_only_authenticated_local_turn_can_complete_as_text():
    token = secrets.token_urlsafe()
    headers = HTTPMessage()
    # Fields used from the 0.19.0 loopback capture. Tool declarations never reach complete().
    turn = {
        "type": "message",
        "id": None,
        "role": "user",
        "content": [{"type": "input_text", "text": "semantica_turn\n"}],
    }
    context = {
        **turn,
        "content": [
            {
                "type": "input_text",
                "text": (
                    "<environment_context>\n\nCurrent working directory: /tmp/test\n"
                    "Approval policy: never\nSandbox policy: read-only\n"
                    "Network access: restricted\n\n\n</environment_context>"
                ),
            }
        ],
    }
    body = {
        "model": "local",
        "stream": True,
        "input": [context, turn],
        "tools": [{"name": "shell"}],
    }
    path = "/v1/responses"
    calls = []
    text = '中文\n\ndata: {"type":"function_call"}'

    def complete():
        calls.append(True)
        return text

    for authorization in ([], ["Basic " + token], ["Bearer incorrect"], ["Bearer " + token] * 2):
        del headers["Authorization"]
        for value in authorization:
            headers["Authorization"] = value
        with pytest.raises(ValueError):
            codex_cli.respond(path, headers, body, token, complete)
    del headers["Authorization"]
    headers["Authorization"] = "Bearer " + token
    for url, request in [
        (path + "?tools=1", body),
        (path, {**body, "stream": 1}),
        (path, {**body, "model": "other"}),
        (path, {**body, "input": [turn, turn]}),
        (path, {**body, "input": [context, {"type": "function_call"}]}),
        (path, {**body, "input": [context, {**turn, "content": []}]}),
    ]:
        with pytest.raises(ValueError):
            codex_cli.respond(url, headers, request, token, complete)
    assert not calls
    mime, raw = codex_cli.respond(path, headers, body, token, complete)
    assert calls == [True] and mime == "text/event-stream"
    done, end = [json.loads(line.removeprefix(b"data: ")) for line in raw.split(b"\n\n") if line]
    assert done["type"] == "response.output_item.done"
    assert done["item"]["type"] == "message" and done["item"]["role"] == "assistant"
    assert done["item"]["content"] == [{"type": "output_text", "text": text}]
    assert end["type"] == "response.completed"


def test_accept_only_complete_single_turn_stdout():
    # JSONL from the isolated runner, with temporary working directory replaced.
    raw = (
        '{"workdir":"/tmp/test","provider":"local","model":"local","approval":"never","sandbox":"read-only"}\n'
        '{"prompt":"semantica_turn\\n"}\n'
        '{"id":"1","msg":{"type":"task_started"}}\n'
        '{"id":"1","msg":{"type":"agent_message","message":"中文\\n已完成"}}\n'
    ).encode()
    assert codex_cli.output(raw) == "中文\n已完成"
    for invalid in [
        raw.rstrip(),
        raw + raw,
        raw[: raw.index(b"task_started")],
        raw.replace(b"read-only", b"workspace-write"),
        raw.replace(b"agent_message", b"exec_command_begin"),
        raw.replace(b'"type":"agent_message"', b'"type":"error","type":"agent_message"'),
        raw.replace(b'"1"', b'"2"', 1),
        raw.replace(b"task_started", b"error"),
        raw.replace(b"semantica_turn", b"other"),
    ]:
        with pytest.raises(ValueError):
            codex_cli.output(invalid)
