import io
import json

import pytest


def answer(content, reason="stop"):
    return (
        b"data: "
        + json.dumps(
            dict(choices=[dict(index=0, delta=dict(content=content), finish_reason=reason)])
        ).encode()
        + b"\n\n"
    )


@pytest.mark.parametrize(
    "body",
    [
        answer("a"),
        answer("a").replace(b'"index": 0', b'"index": 1') + b"data: [DONE]\n",
        answer("a", "tool_calls") + b"data: [DONE]\n",
        answer("x" * 65537),
        b"data: [DONE]\n",
    ],
)
def test_partial_or_unsafe_model_answer(body):
    from semantica_agent.modules.chat.cli_bridge import read_text

    with pytest.raises(ValueError):
        read_text(io.BytesIO(body))


def test_text():
    from semantica_agent.modules.chat.cli_bridge import read_text

    assert read_text(io.BytesIO(answer("中", None) + answer("文") + b"data: [DONE]\n")) == "中文"


@pytest.mark.parametrize("mode", ["normal", "duplicate", "exit", "wrong"])
def test_one_turn_process_and_loopback(mode):
    import sys
    from types import SimpleNamespace

    from semantica_agent.modules.chat import cli_bridge as bridge

    script = """
import http.client,sys
url,mode=sys.argv[1:]
for n in range(2 if mode=="duplicate" else 1):
    conn=http.client.HTTPConnection(url.split("//")[1])
    token=sys.stdin.readline().strip() if not n else token
    conn.request("POST","/turn",b"{}",{"Authorization":token})
    data=conn.getresponse().read()
    token=data.split(b" ")[0].decode()
    print("changed" if mode=="wrong" else data.split(b" ")[1].decode())
sys.exit(1 if mode=="exit" else 0)
"""
    calls = []

    def launch(url, token, home, prompt):
        assert prompt == "semantica_turn"
        return [sys.executable, "-I", "-c", script, url, mode], {}, token.encode()

    def respond(path, headers, body, token, fetch):
        assert headers["Authorization"] == token
        return "text/plain", (token + " " + fetch()).encode()

    adapter = SimpleNamespace(
        launch=launch, respond=respond, output=lambda out: out.decode().strip()
    )

    def exchange():
        return bridge.exchange(adapter, lambda: calls.append(1) or "回答")

    if mode == "normal":
        assert exchange() == "回答"
    else:
        with pytest.raises(ValueError):
            exchange()
    assert calls == [1]


def test_gateway_only_sees_verified_prompt(monkeypatch):
    from semantica_agent.modules.chat import cli_bridge as bridge
    from semantica_agent.modules.chat.grants import Completion

    class Connection:
        def __init__(self, host, **kwargs):
            assert host == "proxy.svc"

        def request(self, method, path, data, headers):
            assert method == "POST" and path == "/v1/chat/completions"
            assert headers["Authorization"] == "Bearer turn"
            payload = Completion.model_validate_json(data)
            assert payload.messages[0].content[0].text == "已检索"
            assert payload.messages[0].content[1].image_url.url.endswith(",YWJj")

        def getresponse(self):
            stream = io.BytesIO(answer("答") + b"data: [DONE]\n")
            stream.status = 200
            return stream

        def close(self):
            pass

    monkeypatch.setattr(bridge, "HTTPSConnection", Connection)
    monkeypatch.setattr(bridge.ssl, "create_default_context", lambda **kw: None)
    assert (
        bridge.completion(
            dict(base_url="https://proxy.svc/v1", model="local", token="turn"),
            dict(message="已检索", images=[dict(data="YWJj")]),
        )
        == "答"
    )


def test_gateway_delta_precedes_cli_exit_but_failure_never_finishes(monkeypatch, capsys):
    from semantica_agent.modules.chat import cli_bridge as bridge

    def complete(payload, prompt, emit):
        return bridge.read_text(
            io.BytesIO(answer("a", None) + answer("b") + b"data: [DONE]\n"), emit
        )

    def mismatch(adapter, fetch):
        assert fetch() == "ab"
        frames = list(map(json.loads, capsys.readouterr().out.splitlines()))
        assert [f["assistantMessageEvent"]["delta"] for f in frames[1:]] == ["a", "b"]
        raise ValueError

    monkeypatch.setattr(bridge, "completion", complete)
    monkeypatch.setattr(bridge, "exchange", mismatch)
    with pytest.raises(ValueError):
        bridge.run({"protocol_family": "openai_codex"}, {})
    assert not capsys.readouterr().out
