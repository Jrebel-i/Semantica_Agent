"""Single-turn loopback proxy. CLI input never determines a gateway URL, tool or message."""

import json
import os
import signal
import ssl
import subprocess
from contextlib import suppress
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from secrets import token_hex
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread
from urllib.parse import urlsplit

if __package__:
    from . import claude_cli, codex_cli
else:
    import claude_cli
    import codex_cli


def read_text(response, emit=None):
    parts = []
    length = 0
    stopped = False
    while line := response.readline(1 << 20):
        if not line.endswith(b"\n"):
            raise ValueError
        if not line.strip():
            continue
        if not line.startswith(b"data:"):
            raise ValueError
        data = line[5:].strip()
        if data == b"[DONE]":
            if stopped and length:
                return "".join(parts)
            raise ValueError
        item = json.loads(data)
        if "error" in item:
            raise ValueError
        if len(item["choices"]) > 1:
            raise ValueError
        for choice in item["choices"]:
            if type(choice.get("index")) is not int or choice["index"] != 0:
                raise ValueError
            delta = choice["delta"]
            reason = choice.get("finish_reason")
            if stopped or reason not in (None, "", "stop") or set(delta) - {"role", "content"}:
                raise ValueError
            text = delta.get("content") or ""
            length += len(text)
            if length > 65536 or not isinstance(text, str):
                raise ValueError
            if text and emit:
                emit(text)
            parts.append(text)
            stopped = reason == "stop"
    raise ValueError


# Sandbox-to-proxy idle limit, independent of the server's upstream model timeout.
# Keep it below the CLI subprocess's 180-second wall-clock limit.
_PROXY_IDLE_TIMEOUT_SECONDS = 120


def completion(payload, prompt, emit=None):
    url = urlsplit(payload["base_url"])
    if url.scheme != "https" or url.port is not None or not url.hostname.endswith(".svc"):
        raise ValueError
    content = [{"type": "text", "text": prompt["message"]}]
    for image in prompt.get("images", []):
        content.append(
            dict(type="image_url", image_url=dict(url="data:image/png;base64," + image["data"]))
        )
    body = dict(model=payload["model"], stream=True, messages=[dict(role="user", content=content)])
    conn = HTTPSConnection(
        url.hostname,
        timeout=_PROXY_IDLE_TIMEOUT_SECONDS,
        context=ssl.create_default_context(cafile="/etc/semantica/ca.crt"),
    )
    try:
        conn.request(
            "POST",
            url.path + "/chat/completions",
            json.dumps(body, ensure_ascii=False).encode(),
            {"Authorization": "Bearer " + payload["token"], "Content-Type": "application/json"},
        )
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError
            return read_text(response, emit)
    finally:
        conn.close()


def _invoke(argv, env, data, home):
    with (
        TemporaryFile() as out,
        subprocess.Popen(
            argv,
            env=env,
            cwd=home,
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child,
    ):
        try:
            child.communicate(data, timeout=180)
            if child.returncode:
                raise ValueError
        finally:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        if out.seek(0, os.SEEK_END) > 1 << 20:
            raise ValueError
        out.seek(0)
        return out.read(1 << 20)


def exchange(adapter, fetch):
    token = token_hex(32)
    called = False
    answer = None

    def once():
        nonlocal called, answer
        if called:
            raise ValueError
        called = True
        answer = fetch()
        return answer

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if (
                    len(lengths) != 1
                    or "Transfer-Encoding" in self.headers
                    or not 0 < int(lengths[0]) <= 1 << 20
                ):
                    raise ValueError
                body = json.loads(self.rfile.read(int(lengths[0])))
                kind, data = adapter.respond(self.path, self.headers, body, token, once)
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.close_connection = True

    with TemporaryDirectory() as home, HTTPServer(("127.0.0.1", 0), Handler) as server:
        args = adapter.launch(
            f"http://127.0.0.1:{server.server_port}", token, home, "semantica_turn"
        )
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            result = adapter.output(_invoke(*args, home))
        finally:
            server.shutdown()
            thread.join()
    if not answer or answer != result:
        raise ValueError
    return answer


def run(payload, prompt):
    adapter = {"openai_codex": codex_cli, "anthropic_claude": claude_cli}[
        payload["protocol_family"]
    ]

    def emit(text):
        frame = dict(
            type="message_update", assistantMessageEvent=dict(type="text_delta", delta=text)
        )
        print(json.dumps(frame), flush=True)

    # Only the authenticated model stream can emit deltas. An interrupted CLI
    # never commits agent_end, so the gateway discards pending SQL.
    print(json.dumps(dict(type="response", command="prompt", success=True)), flush=True)
    exchange(adapter, lambda: completion(payload, prompt, emit))
    print(
        json.dumps(dict(type="agent_end", messages=[dict(role="assistant", stopReason="stop")])),
        flush=True,
    )
