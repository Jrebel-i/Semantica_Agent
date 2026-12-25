import json

import pytest

from semantica_agent.core.llm_protocol import (
    decode_response,
    extract_usage_from_envelope,
    inspect_request,
    normalize_endpoint_url,
    prepare_request,
)


def test_openai_chat_json_object_mode_and_round_trip():
    prepared_json = prepare_request(
        protocol="openai_chat",
        model="fallback-model",
        system_prompt="system",
        user_content="user",
        max_output_tokens=4,
        json_object_mode=True,
    )
    assert json.loads(prepared_json.body_bytes)["response_format"] == {"type": "json_object"}

    prepared = prepare_request(
        protocol="openai_chat",
        model="fallback-model",
        system_prompt="system",
        user_content="user",
        max_output_tokens=12,
        reasoning_effort="medium",
    )
    body = json.loads(prepared.body_bytes)
    assert prepared.endpoint_path == "/chat/completions"
    assert "temperature" not in body
    assert json.loads(prepared_json.body_bytes)["temperature"] == 0.0
    assert "response_format" not in body
    assert body["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "user"},
    ]
    assert inspect_request("openai_chat", prepared.body_bytes) == {
        "model": "fallback-model",
        "max_output_tokens": 12,
        "reasoning_effort": "medium",
        "user_content": "user",
        "system_prompt": "system",
    }
    raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": '{"ok":true}'},
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "reasoning_tokens": 1},
        }
    ).encode()
    decoded = decode_response("openai_chat", raw)
    assert decoded.raw_text == '{"ok":true}'
    assert decoded.input_tokens == 3
    assert decoded.output_tokens == 4
    assert decoded.reasoning_tokens == 1
    assert decoded.content_bytes == len(b'{"ok":true}')
    assert decoded.wire_bytes == len(raw)
    assert not decoded.truncated


def test_responses_and_anthropic_effort_auth_and_path():
    responses = prepare_request(
        protocol="openai_responses",
        model="fallback-model",
        system_prompt="system",
        user_content="user",
        max_output_tokens=9,
        reasoning_effort="medium",
    )
    assert json.loads(responses.body_bytes)["reasoning"] == {"effort": "medium"}
    assert inspect_request("openai_responses", responses.body_bytes)["max_output_tokens"] == 9
    decoded = decode_response(
        "openai_responses",
        json.dumps(
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": '{"ok":true}'}],
                    }
                ],
                "usage": {"input_tokens": 2, "output_tokens": 3},
            }
        ).encode(),
    )
    assert decoded.raw_text == '{"ok":true}'
    assert decoded.input_tokens == 2 and decoded.output_tokens == 3

    anthropic = prepare_request(
        protocol="anthropic_messages",
        model="fallback-model",
        system_prompt="system",
        user_content="user",
        max_output_tokens=9,
        reasoning_effort="medium",
        auth_mode="x_api_key",
        anthropic_version="2024-01-01",
        thinking_mode="adaptive",
    )
    body = json.loads(anthropic.body_bytes)
    assert body["output_config"] == {"effort": "medium"}
    assert body["thinking"] == {"type": "adaptive"}
    assert anthropic.auth_mode == "x_api_key"
    assert anthropic.extra_headers == {"anthropic-version": "2024-01-01"}
    assert "x-api-key" not in {key.lower() for key in anthropic.extra_headers}
    assert normalize_endpoint_url("https://llm.example.test/api/v1", anthropic.endpoint_path) == (
        "https://llm.example.test/api/v1/messages"
    )
    assert normalize_endpoint_url("https://llm.example.test/v1", anthropic.endpoint_path) == (
        "https://llm.example.test/v1/messages"
    )


def test_usage_precedence_nested_reasoning_and_envelope_extraction():
    raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "answer"},
                }
            ],
            "usage": {
                "prompt_tokens": 2,
                "input_tokens": 99,
                "completion_tokens": 3,
                "output_tokens": 88,
                "completion_tokens_details": {"reasoning_tokens": 4},
                "reasoning_tokens": 77,
            },
        }
    ).encode()
    decoded = decode_response("openai_chat", raw)
    assert (decoded.input_tokens, decoded.output_tokens, decoded.reasoning_tokens) == (2, 3, 4)
    assert extract_usage_from_envelope("openai_chat", raw) == {
        "prompt_tokens": 2,
        "completion_tokens": 3,
        "reasoning_tokens": 4,
    }

    responses_raw = json.dumps(
        {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "answer"}],
                }
            ],
            "usage": {
                "input_tokens": 5,
                "output_tokens": 6,
                "output_tokens_details": {"reasoning_tokens": 7},
                "reasoning_tokens": 99,
            },
        }
    ).encode()
    responses = decode_response("openai_responses", responses_raw)
    assert (responses.input_tokens, responses.output_tokens, responses.reasoning_tokens) == (
        5,
        6,
        7,
    )
    assert extract_usage_from_envelope("openai_responses", responses_raw) == {
        "prompt_tokens": 5,
        "completion_tokens": 6,
        "reasoning_tokens": 7,
    }


@pytest.mark.parametrize("value", [True, -1])
def test_invalid_usage_counters_are_rejected(value):
    raw = json.dumps(
        {
            "choices": [{"finish_reason": "stop", "message": {"content": "answer"}}],
            "usage": {"prompt_tokens": value},
        }
    ).encode()
    with pytest.raises(ValueError):
        decode_response("openai_chat", raw)


def test_anthropic_cache_usage_and_text_only_decoding():
    raw = json.dumps(
        {
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "internal"},
                {"type": "text", "text": '{"answer":true}'},
                {"type": "redacted_thinking", "data": "hidden"},
            ],
            "usage": {
                "input_tokens": 2,
                "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 4,
                "output_tokens": 5,
                "output_tokens_details": {"reasoning_tokens": 6},
            },
        }
    ).encode()
    decoded = decode_response("anthropic_messages", raw)
    assert decoded.raw_text == '{"answer":true}'
    assert decoded.input_tokens == 9
    assert decoded.output_tokens == 5
    assert decoded.reasoning_tokens == 6


@pytest.mark.parametrize(
    "protocol, body",
    [
        ("openai_chat", {"choices": [{"message": {"content": None}}]}),
        ("openai_chat", {"choices": [{"finish_reason": []}]}),
        ("openai_chat", {"choices": [{"finish_reason": "unknown", "message": {"content": "{}"}}]}),
        (
            "openai_chat",
            {"choices": [{"finish_reason": "stop", "message": {"role": "user", "content": "{}"}}]},
        ),
        (
            "openai_chat",
            {"choices": [{"message": {"content": "x"}, "finish_reason": "tool_calls"}]},
        ),
        ("openai_chat", {"choices": [{"finish_reason": "stop", "message": {"refusal": "no"}}]}),
        ("openai_responses", {"status": {}}),
        ("openai_responses", {"status": "in_progress", "output": []}),
        ("openai_responses", {"status": "completed", "output": None}),
        ("openai_responses", {"status": "completed", "output": [{"type": "function_call"}]}),
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [
                    {"type": "web_search_call"},
                    {
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "{}"}],
                    },
                ],
            },
        ),
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "status": "in_progress",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "{}"}],
                    }
                ],
            },
        ),
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "status": None,
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "{}"}],
                    }
                ],
            },
        ),
        ("anthropic_messages", {"stop_reason": []}),
        (
            "anthropic_messages",
            {
                "role": "user",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "{}"}],
            },
        ),
        ("anthropic_messages", {"stop_reason": "tool_use", "content": [{"type": "tool_use"}]}),
    ],
)
def test_nonterminal_nonassistant_tool_and_malformed_envelopes_raise_value_error(protocol, body):
    with pytest.raises(ValueError):
        decode_response(protocol, json.dumps(body).encode())


def test_truncation_with_zero_visible_text_returns_truncated():
    chat = decode_response(
        "openai_chat",
        json.dumps(
            {
                "choices": [
                    {"finish_reason": "length", "message": {"role": "assistant", "content": None}}
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 10},
            }
        ).encode(),
    )
    assert chat.truncated and chat.raw_text == "" and chat.output_tokens == 10

    responses = decode_response(
        "openai_responses",
        json.dumps(
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "reasoning", "content": []}],
                "usage": {"input_tokens": 4, "output_tokens": 12},
            }
        ).encode(),
    )
    assert responses.truncated and responses.raw_text == "" and responses.output_tokens == 12

    anthropic = decode_response(
        "anthropic_messages",
        json.dumps(
            {
                "role": "assistant",
                "stop_reason": "max_tokens",
                "content": [{"type": "thinking", "thinking": "budget spent"}],
                "usage": {"input_tokens": 5, "output_tokens": 15},
            }
        ).encode(),
    )
    assert anthropic.truncated and anthropic.raw_text == "" and anthropic.output_tokens == 15


@pytest.mark.parametrize(
    "protocol, raw",
    [
        (
            "openai_chat",
            (
                b'{"model":"m","max_tokens":4,"max_tokens":5,'
                b'"messages":[{"role":"system","content":"s"},{"role":"user","content":"u"}]}'
            ),
        ),
        (
            "openai_chat",
            (
                b'{"model":"m","temperature":NaN,"max_tokens":4,'
                b'"messages":[{"role":"system","content":"s"},{"role":"user","content":"u"}]}'
            ),
        ),
        (
            "openai_responses",
            (
                b'{"model":"m","instructions":"s","input":"u",'
                b'"max_output_tokens":4,"max_output_tokens":6}'
            ),
        ),
        (
            "anthropic_messages",
            (
                b'{"model":"m","system":"s","messages":[{"role":"user","content":"u"}],'
                b'"max_tokens":4,"extra":Infinity}'
            ),
        ),
    ],
)
def test_strict_json_rejects_duplicate_keys_and_nonfinite_constants_inside_valid_requests(
    protocol, raw
):
    with pytest.raises(ValueError):
        inspect_request(protocol, raw)


@pytest.mark.parametrize(
    "protocol, raw",
    [
        (
            "openai_chat",
            (
                b'{"choices":[{"finish_reason":"stop","finish_reason":"stop",'
                b'"message":{"role":"assistant","content":"{}"}}]}'
            ),
        ),
        (
            "openai_responses",
            (
                b'{"status":"completed","score":NaN,"output":[{"type":"message",'
                b'"role":"assistant","content":[{"type":"output_text","text":"{}"}]}]}'
            ),
        ),
        (
            "anthropic_messages",
            (
                b'{"role":"assistant","stop_reason":"end_turn","score":Infinity,'
                b'"content":[{"type":"text","text":"{}"}]}'
            ),
        ),
    ],
)
def test_strict_json_rejects_duplicate_keys_and_nonfinite_constants_inside_valid_responses(
    protocol, raw
):
    with pytest.raises(ValueError):
        decode_response(protocol, raw)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://llm.example.test/v1",
        "https://user:pass@llm.example.test/v1",
        "https://llm.example.test/v1?x=1",
        "https://llm.example.test/v1#fragment",
    ],
)
def test_endpoint_url_rejects_unsafe_forms(url):
    with pytest.raises(ValueError):
        normalize_endpoint_url(url, "/responses")
