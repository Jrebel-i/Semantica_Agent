import inspect
import json
import os
import socket
import threading
import time
from io import BytesIO

import pytest
from pydantic import ValidationError

from semantica_agent.config import Settings
from semantica_agent.core.llm_protocol import prepare_request
from semantica_agent.modules.distillation import synthesis
from semantica_agent.modules.distillation.investigation import HttpInvestigator
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    HttpPlatformDualModelClient,
    _protocol_deadline,
    serialize_semantic_request,
)
from semantica_agent.request_budget import ModelBudget


@pytest.fixture(autouse=True)
def clear_semantica_environment(monkeypatch):
    for key in list(os.environ):
        if key.lower().startswith("semantica_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def budget():
    return ModelBudget(
        window=4096,
        output=128,
        margin=1,
        synthesis_response_bytes=4096,
        audit_output=128,
        audit_response_bytes=4096,
    )


def _envelope(protocol: str, text: str, *, usage: dict | None = None, truncated: bool = False):
    if protocol == "openai_chat":
        return json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length" if truncated else "stop",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
                "usage": usage or {"prompt_tokens": 2, "completion_tokens": 3},
            }
        ).encode()
    if protocol == "openai_responses":
        body = {
            "status": "incomplete" if truncated else "completed",
            "output": (
                [{"type": "reasoning", "content": []}]
                if truncated and not text
                else [
                    {
                        "type": "message",
                        "status": "incomplete" if truncated else "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ]
            ),
            "usage": usage or {"input_tokens": 2, "output_tokens": 3},
        }
        if truncated:
            body["incomplete_details"] = {"reason": "max_output_tokens"}
        return json.dumps(body).encode()
    return json.dumps(
        {
            "role": "assistant",
            "stop_reason": "max_tokens" if truncated else "end_turn",
            "content": (
                [{"type": "thinking", "thinking": "internal"}]
                if truncated and not text
                else [{"type": "text", "text": text}]
            ),
            "usage": usage
            or {
                "input_tokens": 2,
                "cache_creation_input_tokens": 1,
                "cache_read_input_tokens": 2,
                "output_tokens": 3,
            },
        }
    ).encode()


class _FakeResponse(BytesIO):
    def __init__(self, raw: bytes, *, status: int = 200, delay: float = 0.0, captured=None):
        super().__init__(raw)
        self.status = status
        self.headers = {}
        self._delay = delay
        self._captured = captured

    def read(self, size=-1):
        if self._captured is not None:
            self._captured["read_size"] = size
        if self._delay:
            time.sleep(self._delay)
        return super().read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class _FakeConnection:
    def __init__(self, raw: bytes, *, status: int = 200, delay: float = 0.0, captured=None):
        self.raw = raw
        self.status = status
        self.delay = delay
        self.captured = captured if captured is not None else {}
        self.sock = self
        self.closed = False

    def connect(self):
        return None

    def shutdown(self, how):
        self.closed = True

    def close(self):
        self.closed = True

    def request(self, method, path, body, headers):
        self.captured["calls"] = self.captured.get("calls", 0) + 1
        self.captured["method"] = method
        self.captured["path"] = path
        self.captured["headers"] = dict(headers)
        self.captured["body"] = json.loads(body)

    def getresponse(self):
        return _FakeResponse(self.raw, status=self.status, delay=self.delay, captured=self.captured)


def test_disabled_settings_and_baseline_signatures_unchanged(budget):
    settings = Settings(_env_file=None, app_env="test", database_url="sqlite:///./wave_d3.db")
    assert not settings.escalation_enabled
    expected = serialize_semantic_request(
        model="fallback-model",
        budget=budget,
        system_prompt="system",
        payload={"value": 1},
    )
    assert expected == (
        b'{"model":"fallback-model","temperature":0,"max_tokens":128,'
        b'"response_format":{"type":"json_object"},"messages":[{"role":"system",'
        b'"content":"system"},{"role":"user","content":"{\\"value\\":1}"}]}'
    )

    assert list(inspect.signature(HttpPlatformDualModelClient.__init__).parameters) == [
        "self",
        "timeout_seconds",
    ]
    assert list(inspect.signature(HttpPlatformDualModelClient.call_semantic_stage).parameters) == [
        "self",
        "stage",
        "base_url",
        "api_key",
        "model",
        "budget",
        "call_id",
        "system_prompt",
        "payload",
        "disable_thinking",
        "audit",
        "wire_limit",
        "response_byte_limit",
        "execution",
    ]
    assert list(inspect.signature(HttpInvestigator.__init__).parameters) == [
        "self",
        "attempt",
        "wire_limit",
        "semantic",
        "metrics",
        "split_capacity",
        "harvest",
    ]
    assert list(inspect.signature(HttpInvestigator.complete).parameters) == [
        "self",
        "base_url",
        "model",
        "api_key",
        "request",
        "timeout",
    ]


def test_escalation_settings_require_complete_opt_in():
    for kwargs in (
        {"llm_escalation_reasoning_effort": "medium"},
        {"llm_escalation_stage1_task_cap": 1},
        {"llm_escalation_model": "fallback-model", "llm_escalation_protocol": "anthropic_messages"},
        {
            "llm_escalation_model": "fallback-model",
            "llm_escalation_protocol": "anthropic_messages",
            "llm_escalation_auth_mode": "x_api_key",
            "llm_escalation_anthropic_version": "2024-01-01",
            "llm_escalation_reasoning_effort": "medium",
            "llm_escalation_stage1_task_cap": 1,
        },
        {
            "llm_escalation_model": "fallback-model",
            "llm_escalation_protocol": "openai_chat",
            "llm_escalation_base_url": "https://user:pass@llm.example.test/v1",
        },
    ):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None, app_env="test", database_url="sqlite:///./wave_d3.db", **kwargs
            )
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite:///./wave_d3.db",
        llm_escalation_model="fallback-model",
        llm_escalation_protocol="anthropic_messages",
        llm_escalation_auth_mode="x_api_key",
        llm_escalation_anthropic_version="2024-01-01",
        llm_escalation_reasoning_effort="medium",
        llm_escalation_thinking_mode="adaptive",
        llm_escalation_stage1_task_cap=1,
    )
    assert settings.escalation_enabled


@pytest.mark.parametrize(
    "protocol, auth_mode, expected_path",
    [
        ("openai_chat", "x_api_key", "/v1/chat/completions"),
        ("openai_responses", "bearer", "/v1/responses"),
        ("anthropic_messages", "x_api_key", "/v1/messages"),
    ],
)
def test_stage1_and_stage2_explicit_protocols_auth_headers_and_redirect_rejection(
    budget, protocol, auth_mode, expected_path
):
    raw = _envelope(protocol, '{"ok":true}')
    extra_s1 = (
        {"anthropic_version": "2024-01-01", "thinking_mode": "adaptive"}
        if protocol == "anthropic_messages"
        else {}
    )
    captured_s1 = {}
    result = HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
        stage="generate",
        base_url="https://llm.example.test/v1",
        api_key="secret-token",
        model="fallback-model",
        budget=budget,
        call_id="req-1",
        system_prompt="system",
        payload={"value": 1},
        protocol=protocol,
        reasoning_effort="medium",
        auth_mode=auth_mode,
        extra_headers={"X-Trace": "s1"},
        wire_limit=4096,
        response_byte_limit=4096,
        connection_factory=lambda h, p, timeout: _FakeConnection(raw, captured=captured_s1),
        **extra_s1,
    )
    assert result == {"ok": True}
    assert captured_s1["path"] == expected_path
    assert captured_s1["headers"]["X-Trace"] == "s1"
    if auth_mode == "x_api_key":
        assert captured_s1["headers"]["x-api-key"] == "secret-token"
        assert "Authorization" not in captured_s1["headers"]
    else:
        assert captured_s1["headers"]["Authorization"] == "Bearer secret-token"
        assert "x-api-key" not in captured_s1["headers"]
    if protocol == "openai_chat":
        assert captured_s1["body"]["response_format"] == {"type": "json_object"}

    redirect_cap = {}
    with pytest.raises(DualModelCallError) as exc:
        HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="secret-token",
            model="fallback-model",
            budget=budget,
            call_id="req-redir",
            system_prompt="system",
            payload={"value": 1},
            protocol=protocol,
            auth_mode=auth_mode,
            connection_factory=lambda h, p, timeout: _FakeConnection(
                b"", status=307, captured=redirect_cap
            ),
            **extra_s1,
        )
    assert exc.value.code == "MIGRATION_MODEL_HTTP_ERROR"
    assert redirect_cap["calls"] == 1

    prepared = prepare_request(
        protocol=protocol,
        model="fallback-model",
        system_prompt="system",
        user_content='{"value":1}',
        max_output_tokens=64,
        reasoning_effort="medium",
        auth_mode=auth_mode,
        anthropic_version="2024-01-01" if protocol == "anthropic_messages" else None,
        thinking_mode="adaptive" if protocol == "anthropic_messages" else None,
        json_object_mode=protocol == "openai_chat",
    )
    captured_s2 = {}
    answer = HttpInvestigator().complete_protocol(
        base_url="https://llm.example.test/v1",
        model="fallback-model",
        api_key="secret-token",
        request=prepared.body_bytes,
        timeout=2,
        protocol=protocol,
        auth_mode=auth_mode,
        extra_headers=prepared.extra_headers,
        connection_factory=lambda h, p, timeout: _FakeConnection(raw, captured=captured_s2),
    )
    assert answer == {"ok": True}
    assert captured_s2["path"] == expected_path
    if auth_mode == "x_api_key":
        assert captured_s2["headers"]["x-api-key"] == "secret-token"
        assert "Authorization" not in captured_s2["headers"]
    else:
        assert captured_s2["headers"]["Authorization"] == "Bearer secret-token"

    redir_s2 = {}
    with pytest.raises(ValueError):
        HttpInvestigator().complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="secret-token",
            request=prepared.body_bytes,
            timeout=2,
            protocol=protocol,
            auth_mode=auth_mode,
            extra_headers=prepared.extra_headers,
            connection_factory=lambda h, p, timeout: _FakeConnection(
                b"", status=307, captured=redir_s2
            ),
        )
    assert redir_s2["calls"] == 1


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize(
    "bad_text",
    [
        '```json\n{"ok":true}\n```',
        'prefix {"ok":true}',
        '{"a":1,"a":2}',
        '{"a":NaN}',
        '{"a":Infinity}',
        "[1,2,3]",
    ],
)
def test_strict_semantic_json_rejected_across_all_protocols_in_both_clients(
    budget, protocol, bad_text
):
    raw = _envelope(protocol, bad_text)
    extra_s1 = {"anthropic_version": "2024-01-01"} if protocol == "anthropic_messages" else {}
    with pytest.raises(DualModelCallError) as exc:
        HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="req-bad",
            system_prompt="system",
            payload={},
            protocol=protocol,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
            **extra_s1,
        )
    assert exc.value.code == "MIGRATION_MODEL_INVALID_JSON"

    prepared = prepare_request(
        protocol=protocol,
        model="fallback-model",
        system_prompt="system",
        user_content="{}",
        max_output_tokens=64,
        anthropic_version="2024-01-01" if protocol == "anthropic_messages" else None,
    )
    harvested = []
    with pytest.raises(synthesis.InvalidResponse):
        HttpInvestigator(harvest=harvested.append).complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=prepared.body_bytes,
            timeout=2,
            protocol=protocol,
            extra_headers=prepared.extra_headers,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
        )
    assert harvested == []


def test_stage2_usage_overrun_rejected_envelope_accounting_and_harvest_before_rejection():
    prepared = prepare_request(
        protocol="anthropic_messages",
        model="fallback-model",
        system_prompt="system",
        user_content="{}",
        max_output_tokens=10,
        auth_mode="x_api_key",
        anthropic_version="2024-01-01",
    )
    harvested = []
    metrics = {}
    attempt = synthesis.Attempt("run-1", None)
    raw = _envelope(
        "anthropic_messages",
        '{"physical":"col_a"}',
        usage={
            "input_tokens": 100,
            "cache_creation_input_tokens": 200,
            "cache_read_input_tokens": 5000,
            "output_tokens": 8,
        },
    )
    with (
        pytest.raises(synthesis.ResponseBudgetError),
        attempt.model(1, len(prepared.body_bytes), 10, 1),
    ):
        HttpInvestigator(
            attempt,
            semantic=True,
            split_capacity=True,
            harvest=harvested.append,
            metrics=metrics,
        ).complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=prepared.body_bytes,
            timeout=2,
            protocol="anthropic_messages",
            auth_mode="x_api_key",
            extra_headers=prepared.extra_headers,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
        )
    assert harvested == [{"physical": "col_a"}]
    assert metrics["prompt_tokens"] == 5300
    assert list(attempt._actual.values()) == [{"input_tokens": 5300, "output_tokens": 8}]

    empty_stop = json.dumps(
        {
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": ""}}],
            "usage": {
                "prompt_tokens": 7,
                "completion_tokens": 11,
                "completion_tokens_details": {"reasoning_tokens": None},
            },
        }
    ).encode()
    chat_req = prepare_request(
        protocol="openai_chat",
        model="fallback-model",
        system_prompt="system",
        user_content="{}",
        max_output_tokens=10,
    )
    attempt2 = synthesis.Attempt("run-2", None)
    with (
        pytest.raises(synthesis.ResponseBudgetError),
        attempt2.model(1, len(chat_req.body_bytes), 10, 1),
    ):
        HttpInvestigator(attempt2, semantic=True).complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=chat_req.body_bytes,
            timeout=2,
            protocol="openai_chat",
            connection_factory=lambda h, p, timeout: _FakeConnection(empty_stop),
        )
    assert list(attempt2._actual.values()) == [{"input_tokens": 7, "output_tokens": 11}]


def test_zero_byte_limits_and_reasoning_only_truncation_and_deadline_enforced(budget, monkeypatch):
    raw = _envelope("openai_chat", '{"ok":true}')
    with pytest.raises(DualModelCallError) as exc:
        HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="req-zero",
            system_prompt="system",
            payload={},
            protocol="openai_chat",
            response_byte_limit=0,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
        )
    assert exc.value.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
    assert exc.value.capacity_reason == "response_bytes"

    with pytest.raises(DualModelCallError) as wire_exc:
        HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="req-wire-zero",
            system_prompt="system",
            payload={},
            protocol="openai_chat",
            wire_limit=0,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
        )
    assert wire_exc.value.capacity_reason == "wire_bytes"

    chat_req = prepare_request(
        protocol="openai_chat",
        model="fallback-model",
        system_prompt="system",
        user_content="{}",
        max_output_tokens=64,
    )
    with pytest.raises(synthesis.OutputCapacityError) as s2_zero:
        HttpInvestigator(split_capacity=True).complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=chat_req.body_bytes,
            timeout=2,
            protocol="openai_chat",
            response_byte_limit=0,
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
        )
    assert s2_zero.value.reason == "content_bytes"

    trunc_raw = _envelope("openai_responses", "", truncated=True)
    with pytest.raises(DualModelCallError) as trunc_exc:
        HttpPlatformDualModelClient(timeout_seconds=2).call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="req-trunc",
            system_prompt="system",
            payload={},
            protocol="openai_responses",
            connection_factory=lambda h, p, timeout: _FakeConnection(trunc_raw),
        )
    assert trunc_exc.value.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
    assert trunc_exc.value.capacity_reason == "finish_length"

    def slow_getaddrinfo(*args, **kwargs):
        time.sleep(0.25)
        raise socket.gaierror("slow dns")

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    started = time.monotonic()
    with pytest.raises(DualModelCallError) as dns_exc:
        HttpPlatformDualModelClient(timeout_seconds=0.03).call_protocol_stage(
            stage="generate",
            base_url="http://example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="req-dns",
            system_prompt="system",
            payload={},
            protocol="openai_chat",
        )
    elapsed = time.monotonic() - started
    assert dns_exc.value.code == "MIGRATION_MODEL_UNREACHABLE"
    assert elapsed < 0.15


def test_reserved_headers_and_missing_anthropic_version_and_timeout_status(budget):
    with pytest.raises(ValueError, match="reserved transport header"):
        HttpPlatformDualModelClient().call_protocol_stage(
            stage="generate",
            base_url="https://llm.example.test/v1",
            api_key="token",
            model="fallback-model",
            budget=budget,
            call_id="request",
            system_prompt="system",
            payload={},
            protocol="openai_chat",
            extra_headers={"authorization": "attacker"},
            connection_factory=lambda *args, **kwargs: None,
        )

    anth_req = prepare_request(
        protocol="anthropic_messages",
        model="fallback-model",
        system_prompt="system",
        user_content="{}",
        max_output_tokens=16,
        anthropic_version="2024-01-01",
    )
    with pytest.raises(ValueError, match="anthropic_version"):
        HttpInvestigator().complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=anth_req.body_bytes,
            timeout=2,
            protocol="anthropic_messages",
            connection_factory=lambda *args, **kwargs: _FakeConnection(b"{}"),
        )

    with pytest.raises(ValueError, match="anthropic_version"):
        HttpInvestigator().complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=anth_req.body_bytes,
            timeout=2,
            protocol="anthropic_messages",
            extra_headers={"Anthropic-Version": ""},
            connection_factory=lambda *args, **kwargs: _FakeConnection(b"{}"),
        )

    release = threading.Event()
    late_sock = BytesIO()

    class LateConn:
        def __init__(self):
            self.sock = None

        def connect(self):
            release.wait(1.0)
            self.sock = late_sock

        def close(self):
            if self.sock is not None:
                self.sock.close()

    late_conn = LateConn()
    with pytest.raises(TimeoutError), _protocol_deadline(late_conn, 0.02):
        pass
    late_conn.close()
    release.set()
    for thread in threading.enumerate():
        if thread.name == "migration-protocol-connect":
            thread.join(timeout=1.0)
    assert late_sock.closed

    with pytest.raises(TimeoutError):
        HttpInvestigator().complete_protocol(
            base_url="https://llm.example.test/v1",
            model="fallback-model",
            api_key="token",
            request=anth_req.body_bytes,
            timeout=2,
            protocol="anthropic_messages",
            anthropic_version="2024-01-01",
            connection_factory=lambda *args, **kwargs: _FakeConnection(b"", status=504),
        )
