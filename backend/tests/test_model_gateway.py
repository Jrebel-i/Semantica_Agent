"""Personal LiteLLM model discovery at the HTTP boundary, without network access."""

import json
from http.client import HTTPConnection, HTTPSConnection
from io import BytesIO
from secrets import token_hex

import pytest

from semantica_agent.modules.workspace.model_gateway import ModelGateway, ModelGatewayError


class GatewaySocket:
    def __init__(self):
        self.request = bytearray()
        self.response = b""

    def sendall(self, data):
        self.request.extend(data)

    def makefile(self, mode):
        return BytesIO(self.response)

    def close(self):
        pass


@pytest.fixture
def gateway(monkeypatch):
    sock = GatewaySocket()
    key = token_hex()

    def connect(conn):
        assert isinstance(conn, HTTPSConnection)
        assert conn.host == "gateway.invalid"
        conn.sock = sock

    monkeypatch.setattr(HTTPSConnection, "connect", connect)
    monkeypatch.setattr(HTTPConnection, "connect", connect)

    def sync(body, *, status=200, headers=b""):
        sock.response = f"HTTP/1.1 {status} Test\r\n".encode() + headers + b"\r\n" + body
        return ModelGateway().list_models(base_url="https://gateway.invalid/v1/", api_key=key)

    return sync, key, sock


def test_personal_catalog_preserves_ids_and_applies_runner_compatibility(gateway):
    sync, key, sock = gateway
    response = {
        "object": "list",
        "data": [
            {"id": "deepseek-v4.1-flash#claude", "object": "model", "owned_by": key},
            {"id": "gpt-5-codex#codex"},
            {"id": "qwen3-coder-plus"},
        ],
    }
    assert sync(json.dumps(response).encode()) == {
        "deepseek-v4.1-flash#claude": ["pi_rpc", "anthropic_claude"],
        "gpt-5-codex#codex": ["pi_rpc", "openai_codex"],
        "qwen3-coder-plus": ["pi_rpc", "anthropic_claude", "openai_codex"],
    }
    lines = sock.request.split(b"\r\n")
    assert lines[0] == b"GET /v1/models HTTP/1.1"
    assert f"Authorization: Bearer {key}".encode() in lines
    assert sock.request.count(key.encode()) == 1


def test_explicit_empty_catalog_is_success(gateway):
    sync, _, _ = gateway
    assert sync(b'{"data":[]}') == {}


@pytest.mark.parametrize(
    "body",
    [
        b'{"data":[',
        b"{}",
        b'{"data":null}',
        b'{"data":[],"error":"failed"}',
        b'{"data":[],"has_more":true}',
        b'{"data":[{"id":"ok"},null]}',
        b'{"data":[{"id":12}]}',
        b'{"data":[{"id":"unsafe model"}]}',
        b'{"data":[{"id":"prefix-KEY#claude"}]}',
        pytest.param(b'{"data":[]}' + b" " * 2**21, id="oversized"),
    ],
)
def test_bad_catalog_fails_whole_sync_without_echoing_key(gateway, body):
    sync, key, _ = gateway
    with pytest.raises(ModelGatewayError) as error:
        sync(body.replace(b"KEY", key.encode()))
    assert key not in str(error.value)


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (302, b"Location: https://other.invalid/\r\n"),
        (401, b""),
        (206, b""),
        (200, b"Content-Length: 999\r\n"),
    ],
)
def test_redirect_or_incomplete_catalog_is_never_accepted(gateway, status, headers):
    sync, _, sock = gateway
    with pytest.raises(ModelGatewayError):
        sync(b'{"data":[]}', status=status, headers=headers)
    assert sock.request.count(b"GET ") == 1
