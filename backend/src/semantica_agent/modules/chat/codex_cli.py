"""Standalone adapter for the pinned Codex CLI 0.19.0 in the runner image."""

import hmac
import json
import re
from collections.abc import Callable
from http.client import HTTPMessage

_TURN = "semantica_turn"


def launch(
    base_url: str, token: str, home: str, prompt: str
) -> tuple[list[str], dict[str, str], bytes]:
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", base_url)
    if not match or int(match[1]) > 65535 or not token or prompt != _TURN:
        raise ValueError
    env = {
        "HOME": home,
        "CODEX_HOME": home,
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LOCAL_KEY": token,
    }
    provider = (
        'model_providers.local={name="local",'
        f'base_url="{base_url}/v1",env_key="LOCAL_KEY",'
        'wire_api="responses",stream_max_retries=0,request_max_retries=0}'
    )
    argv = ["/opt/agent/bin/codex", "exec", "--skip-git-repo-check", "--json", "-s", "read-only"]
    argv.extend(["-c", 'model_provider="local"', "-c", provider, "-m", "local"])
    argv.extend(["-c", 'history.persistence="none"', "-c", "project_doc_max_bytes=0", "-"])
    return argv, env, (prompt + "\n").encode()


def _isolated_context(message: object) -> bool:
    match message:
        case {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": str(context)}],
        }:
            return bool(
                re.fullmatch(
                    r"<environment_context>\n\nCurrent working directory: /[^\n]*\n"
                    r"Approval policy: never\nSandbox policy: read-only\n"
                    r"Network access: restricted\n\n\n</environment_context>",
                    context,
                )
            )
        case _:
            return False


def respond(
    path: str, headers: HTTPMessage, body: dict, token: str, complete: Callable[[], str]
) -> tuple[str, bytes]:
    """Only the authenticated bridge can supply text. Never forward CLI tools or input."""
    auth = headers.get_all("Authorization", [])
    if (
        path != "/v1/responses"
        or not token
        or len(auth) != 1
        or not hmac.compare_digest(auth[0].encode(), f"Bearer {token}".encode())
    ):
        raise ValueError
    turn = {
        "type": "message",
        "id": None,
        "role": "user",
        "content": [{"type": "input_text", "text": _TURN + "\n"}],
    }
    messages = body.get("input")
    if (
        body.get("model") != "local"
        or body.get("stream") is not True
        or not isinstance(messages, list)
        or len(messages) != 2
        or not _isolated_context(messages[0])
        or messages[1] != turn
    ):
        raise ValueError
    text = complete()
    if not isinstance(text, str) or not text.strip():
        raise ValueError
    item = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    events = (
        {"type": "response.output_item.done", "item": item},
        {"type": "response.completed", "response": {"id": "resp_1"}},
    )
    return "text/event-stream", "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def output(stdout: bytes) -> str:
    """0.19.0 has no task_completed JSONL frame. The caller must also check exit status."""
    lines = stdout.split(b"\n")
    if len(lines) != 5 or lines[-1]:
        raise ValueError
    config, prompt, start, end = (
        json.loads(line.decode(), object_pairs_hook=_unique_fields) for line in lines[:-1]
    )
    if not isinstance(config, dict) or not isinstance(config.pop("workdir", None), str):
        raise ValueError
    if (
        config
        != {"provider": "local", "model": "local", "approval": "never", "sandbox": "read-only"}
        or prompt != {"prompt": _TURN + "\n"}
        or start != {"id": "1", "msg": {"type": "task_started"}}
        or not isinstance(end, dict)
        or not isinstance(end.get("msg"), dict)
    ):
        raise ValueError
    message = end["msg"].pop("message", None)
    if (
        end != {"id": "1", "msg": {"type": "agent_message"}}
        or not isinstance(message, str)
        or not message.strip()
    ):
        raise ValueError
    return message
