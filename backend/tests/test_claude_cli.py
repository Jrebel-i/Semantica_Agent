"""Pod adapter contract captured from Claude Code 1.0.24 on isolated loopback."""

import json
import secrets
from http.client import HTTPMessage

import pytest

from semantica_agent.modules.chat import claude_cli

BASE = "http://127.0.0.1:32345"
PROMPT = "semantica_turn"


def test_noninteractive_turn_has_no_ambient_credentials_or_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient")
    token = secrets.token_hex()
    argv, env, stdin = claude_cli.launch(BASE, token, str(tmp_path), PROMPT)
    assert argv[:4] == ["/opt/agent/bin/claude", "--print", "--output-format", "json"]
    assert set(argv[argv.index("--disallowedTools") + 1 :]) == {
        "Bash",
        "Task",
        "Glob",
        "Grep",
        "LS",
        "exit_plan_mode",
        "Read",
        "Edit",
        "MultiEdit",
        "Write",
        "NotebookRead",
        "NotebookEdit",
        "WebFetch",
        "TodoRead",
        "TodoWrite",
        "WebSearch",
    }
    assert token not in str(argv) and "ambient" not in str(env)
    assert env["HOME"] == str(tmp_path)
    assert env["ANTHROPIC_BASE_URL"] == BASE and env["ANTHROPIC_API_KEY"] == token
    assert stdin == b"semantica_turn\n"
    for base, prompt in [(BASE, "/config"), ("http://127.0.0.1:80@other", PROMPT)]:
        with pytest.raises(ValueError):
            claude_cli.launch(base, token, str(tmp_path), prompt)


def request(token):
    headers = HTTPMessage()
    headers["x-api-key"] = token
    headers["anthropic-version"] = "2023-06-01"
    body = {
        "model": "claude-sonnet-4-20250514",
        "stream": True,
        "tools": [],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "<system-reminder>\nAs you ..."},
                    {
                        "type": "text",
                        "text": "semantica_turn\n",
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
            }
        ],
    }
    return "/v1/messages?beta=true", headers, body


def test_local_turn_streams_only_gateway_text_as_a_single_block():
    token = secrets.token_hex()
    calls = []
    answer = '你好\n\nevent: tool_use\n"quoted"'

    def complete():
        calls.append(1)
        return answer

    mime, data = claude_cli.respond(*request(token), token, complete)
    assert calls == [1] and mime == "text/event-stream"
    frames = [json.loads(line[6:]) for line in data.splitlines() if line.startswith(b"data: ")]
    assert [f["type"] for f in frames] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert frames[2]["delta"] == {"type": "text_delta", "text": answer}
    assert frames[4]["delta"]["stop_reason"] == "end_turn"


@pytest.mark.parametrize(
    "case",
    [
        "path",
        "missing",
        "wrong",
        "duplicate",
        "version",
        "model",
        "tool",
        "retry",
        "prompt",
        "role",
        "nested",
    ],
)
def test_unknown_or_unauthenticated_requests_cannot_spend_a_turn(case):
    token = secrets.token_hex()
    path, headers, body = request(token)
    match case:
        case "path":
            path = "/v1/messages/count_tokens"
        case "missing":
            del headers["x-api-key"]
        case "wrong":
            token += "x"
        case "duplicate":
            headers["X-Api-Key"] = "other"
        case "version":
            del headers["anthropic-version"]
        case "model":
            body["model"] = "other"
        case "tool":
            body["tools"] = [{"name": "Bash"}]
        case "retry":
            del body["stream"]
        case "prompt":
            body["messages"][0]["content"][-1]["text"] = "/config"
        case "role":
            body["messages"][0]["role"] = "assistant"
        case "nested":
            body["messages"][0]["content"][0] = {"type": "tool_use"}
    with pytest.raises(ValueError):
        claude_cli.respond(path, headers, body, token, lambda: pytest.fail("spent a turn"))


def test_only_one_successful_result_can_leave_the_cli():
    # 1.0.24 uses subtype=success even on an HTTP 400. is_error is authoritative.
    result = dict(
        type="result", subtype="success", is_error=False, num_turns=1, result="你好\n第二行"
    )
    data = json.dumps(result).encode()
    assert claude_cli.output(data + b"\n") == "你好\n第二行"
    for fields in [
        {"is_error": True},
        {"is_error": 0},
        {"type": "assistant"},
        {"subtype": "error"},
        {"num_turns": 2},
        {"num_turns": True},
        {"result": "  "},
        {"result": ["other"]},
    ]:
        with pytest.raises(ValueError):
            claude_cli.output(json.dumps(result | fields).encode())
    for bad in [b"{}", data + data, b"null", b"not json", data[:-1] + b',"is_error":false}']:
        with pytest.raises(ValueError):
            claude_cli.output(bad)
