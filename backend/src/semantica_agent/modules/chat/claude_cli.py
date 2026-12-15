"""Standalone Claude Code 1.0.24 adapter for the sandbox loopback bridge."""

import hmac
import json
import re
from collections.abc import Callable
from http.client import HTTPMessage

_MODEL = "claude-sonnet-4-20250514"
_PROMPT = "semantica_turn"
# 1.0.24 needs one argv element per tool. Also verify the resulting request.
_DENIED = (
    "Bash Task Glob Grep LS exit_plan_mode Read Edit MultiEdit Write "
    "NotebookRead NotebookEdit WebFetch TodoRead TodoWrite WebSearch"
).split()


def launch(
    base_url: str, token: str, home: str, prompt: str
) -> tuple[list[str], dict[str, str], bytes]:
    port = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", base_url)
    if not port or int(port[1]) > 65535 or not token or prompt != _PROMPT:
        raise ValueError("Invalid local turn")
    argv = [
        "/opt/agent/bin/claude",
        "--print",
        "--output-format",
        "json",
        "--model",
        _MODEL,
        "--disallowedTools",
        *_DENIED,
    ]
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_API_KEY": token,
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    return argv, env, (prompt + "\n").encode()


def respond(
    path: str, headers: HTTPMessage, body: dict, token: str, complete: Callable[[], str]
) -> tuple[str, bytes]:
    """Only a tool-free local request can trigger the bridge's single-use completion."""
    keys = headers.get_all("x-api-key", [])
    if (
        path != "/v1/messages?beta=true"
        or not token
        or len(keys) != 1
        or not hmac.compare_digest(keys[0].encode(), token.encode())
        or headers.get_all("anthropic-version") != ["2023-06-01"]
        or body.get("model") != _MODEL
        or body.get("stream") is not True
        or body.get("tools") != []
    ):
        raise ValueError("Invalid local request")
    messages = body.get("messages")
    if (
        not isinstance(messages, list)
        or len(messages) != 1
        or not isinstance(messages[0], dict)
        or messages[0].get("role") != "user"
    ):
        raise ValueError("Invalid messages")
    content = messages[0].get("content")
    # The first block is Claude's local system reminder. Neither block is forwarded.
    if (
        not isinstance(content, list)
        or len(content) != 2
        or not all(isinstance(c, dict) and c.get("type") == "text" for c in content)
        or content[-1].get("text") != _PROMPT + "\n"
    ):
        raise ValueError("Invalid marker")
    text = complete()
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Empty completion")
    message = {
        "id": "msg_local",
        "type": "message",
        "role": "assistant",
        "model": _MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 0},
        },
        {"type": "message_stop"},
    ]
    data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return "text/event-stream", data.encode()


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field")
    return fields


def output(stdout: bytes) -> str:
    result = json.loads(stdout.decode("utf-8"), object_pairs_hook=_unique)
    if (
        not isinstance(result, dict)
        or result.get("type") != "result"
        or result.get("subtype") != "success"
        or result.get("is_error") is not False
        or type(result.get("num_turns")) is not int
        or result["num_turns"] != 1
        or not isinstance(result.get("result"), str)
        or not result["result"].strip()
    ):
        raise ValueError("Invalid CLI result")
    return result["result"]
