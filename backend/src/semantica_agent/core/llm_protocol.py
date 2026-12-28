"""Pure request and response adapters for supported LLM HTTP protocols."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal
from urllib.parse import urlsplit

Protocol = Literal["openai_chat", "openai_responses", "anthropic_messages"]
StructuredOutputMode = Literal["json_schema", "forced_tool", "json_object", "prompt"]
AuthMode = Literal["bearer", "x_api_key"]


@dataclass(frozen=True)
class PreparedLlmRequest:
    protocol: Protocol
    endpoint_path: str
    body_bytes: bytes
    auth_mode: AuthMode
    extra_headers: dict[str, str]
    model: str
    max_output_tokens: int
    reasoning_effort: str | None

    @property
    def request_sha256(self) -> str:
        return sha256(self.body_bytes).hexdigest()


@dataclass(frozen=True)
class DecodedLlmResponse:
    raw_text: str
    finish_reason: str | None
    truncated: bool
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    content_bytes: int
    wire_bytes: int


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _loads(raw_bytes: bytes) -> Any:
    return json.loads(
        raw_bytes.decode("utf-8"),
        object_pairs_hook=_unique_pairs,
        parse_constant=_reject_constant,
    )


def _body_bytes(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _output_fields(
    protocol: Protocol,
    mode: StructuredOutputMode,
    schema_name: str | None,
    schema: dict[str, Any] | None,
    tool_name: str | None,
) -> dict[str, Any]:
    if mode == "prompt":
        return {}
    if mode in ("forced_tool", "json_schema") and not schema:
        raise ValueError("structured output requires a schema")
    if mode == "forced_tool":
        if not tool_name or protocol == "openai_responses":
            raise ValueError("forced tool needs a name and a compatible protocol")
        if protocol == "anthropic_messages":
            return {
                "tools": [{"name": tool_name, "input_schema": schema}],
                "tool_choice": {"type": "tool", "name": tool_name},
            }
        function = {"name": tool_name, "parameters": schema, "strict": True}
        return {
            "tools": [{"type": "function", "function": function}],
            "tool_choice": {"type": "function", "function": {"name": tool_name}},
            "parallel_tool_calls": False,
        }
    fmt: dict[str, Any] = {"type": mode}
    if mode == "json_schema":
        if protocol == "anthropic_messages":
            return {"output_config": {"format": {**fmt, "schema": schema}}}
        if not schema_name:
            raise ValueError("missing schema name")
        definition = {"name": schema_name, "strict": True, "schema": schema}
        if protocol == "openai_chat":
            fmt["json_schema"] = definition
        else:
            fmt.update(definition)
    elif mode != "json_object" or protocol == "anthropic_messages":
        raise ValueError("unsupported structured output mode")
    return {"text": {"format": fmt}} if protocol == "openai_responses" else {"response_format": fmt}


def prepare_request(
    *,
    protocol: Protocol,
    model: str,
    system_prompt: str,
    user_content: str,
    max_output_tokens: int,
    temperature: float = 0.0,
    reasoning_effort: str | None = None,
    auth_mode: AuthMode | None = None,
    anthropic_version: str | None = None,
    thinking_mode: Literal["adaptive", "disabled"] | None = None,
    disable_thinking: bool = False,
    json_object_mode: bool = False,
    structured_output_mode: StructuredOutputMode | None = None,
    schema_name: str | None = None,
    schema: dict[str, Any] | None = None,
    tool_name: str | None = None,
    use_max_completion_tokens: bool = False,
) -> PreparedLlmRequest:
    mode = structured_output_mode
    if mode is None:
        mode = "json_object" if json_object_mode and protocol == "openai_chat" else "prompt"
    fields = _output_fields(protocol, mode, schema_name, schema, tool_name)
    selected_auth = auth_mode or "bearer"
    if selected_auth not in ("bearer", "x_api_key"):
        raise ValueError("unsupported auth mode")
    if protocol == "openai_chat":
        token_field = "max_completion_tokens" if use_max_completion_tokens else "max_tokens"
        body: dict[str, Any] = {
            "model": model,
            **({"temperature": temperature} if reasoning_effort is None else {}),
            token_field: max_output_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        body.update(fields)
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if disable_thinking:
            body["thinking"] = {"type": "disabled"}
        return PreparedLlmRequest(
            protocol=protocol,
            endpoint_path="/chat/completions",
            body_bytes=_body_bytes(body),
            auth_mode=selected_auth,
            extra_headers={},
            model=model,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
        )
    if protocol == "openai_responses":
        body = {
            "model": model,
            "instructions": system_prompt,
            "input": user_content,
            "max_output_tokens": max_output_tokens,
            **fields,
        }
        if reasoning_effort is not None:
            body["reasoning"] = {"effort": reasoning_effort}
        return PreparedLlmRequest(
            protocol=protocol,
            endpoint_path="/responses",
            body_bytes=_body_bytes(body),
            auth_mode=selected_auth,
            extra_headers={},
            model=model,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
        )
    if protocol != "anthropic_messages":
        raise ValueError("unsupported LLM protocol")
    if not anthropic_version:
        raise ValueError("anthropic_version is required")
    body = {
        "model": model,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_content}],
        "max_tokens": max_output_tokens,
        **fields,
    }
    selected_thinking = "disabled" if disable_thinking else thinking_mode
    if selected_thinking == "adaptive":
        body["thinking"] = {"type": "adaptive"}
    elif selected_thinking == "disabled":
        body["thinking"] = {"type": "disabled"}
    if selected_thinking == "disabled":
        reasoning_effort = None
    if reasoning_effort is not None:
        body.setdefault("output_config", {})["effort"] = reasoning_effort
    return PreparedLlmRequest(
        protocol=protocol,
        endpoint_path="/v1/messages",
        body_bytes=_body_bytes(body),
        auth_mode=selected_auth,
        extra_headers={"anthropic-version": anthropic_version},
        model=model,
        max_output_tokens=max_output_tokens,
        reasoning_effort=reasoning_effort,
    )


def validate_output_fields(protocol, body, mode, schema_name, tool_name):
    """Validate the complete structured-output envelope against its selected profile."""
    formats = {}
    if "response_format" in body:
        formats["openai_chat"] = body["response_format"]
    for field, owner in (("text", "openai_responses"), ("output_config", "anthropic_messages")):
        container = body.get(field, {})
        if not isinstance(container, dict):
            raise ValueError("invalid output configuration")
        if "format" in container:
            formats[owner] = container["format"]
    if mode != "forced_tool" and ("tools" in body or "tool_choice" in body):
        raise ValueError("unexpected tools")
    if mode in ("forced_tool", "prompt") and formats:
        raise ValueError("unexpected output format")
    if mode == "prompt":
        return
    if mode == "forced_tool":
        tools = body.get("tools")
        if (
            not tool_name
            or not isinstance(tools, list)
            or len(tools) != 1
            or not isinstance(tools[0], dict)
        ):
            raise ValueError("expected one tool")
        tool = tools[0]
        if protocol == "anthropic_messages":
            choice = {"type": "tool", "name": tool_name}
            schema = tool.get("input_schema")
        elif protocol == "openai_chat" and tool.get("type") == "function":
            choice = {"type": "function", "function": {"name": tool_name}}
            tool = tool.get("function")
            if (
                not isinstance(tool, dict)
                or tool.get("strict") is not True
                or body.get("parallel_tool_calls") is not False
            ):
                raise ValueError("invalid function")
            schema = tool.get("parameters")
        else:
            raise ValueError("invalid tool protocol")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("invalid tool schema")
        if tool.get("name") != tool_name or body.get("tool_choice") != choice:
            raise ValueError("tool mismatch")
    else:
        fmt = formats.get(protocol)
        if len(formats) != 1 or not isinstance(fmt, dict) or fmt.get("type") != mode:
            raise ValueError("format mismatch")
        if mode == "json_object" and protocol != "anthropic_messages":
            return
        if mode != "json_schema":
            raise ValueError("invalid format")
        definition = fmt.get("json_schema") if protocol == "openai_chat" else fmt
        if not isinstance(definition, dict) or (
            protocol != "anthropic_messages"
            and (definition.get("strict") is not True or definition.get("name") != schema_name)
        ):
            raise ValueError("invalid schema definition")
        schema = definition.get("schema")
    if not isinstance(schema, dict) or not schema:
        raise ValueError("missing schema")
    return schema


def inspect_request(
    protocol: Protocol, raw_bytes: bytes, *, include_prompt_mode: bool = False
) -> dict[str, Any]:
    body = _loads(raw_bytes)
    if not isinstance(body, dict):
        raise ValueError("request must be an object")
    if protocol == "openai_chat":
        messages = body.get("messages")
        if not isinstance(messages, list):
            raise ValueError("messages missing")
        system_values: list[str] = []
        user_values: list[str] = []
        for item in messages:
            if not isinstance(item, dict):
                raise ValueError("message must be an object")
            if item.get("role") == "system":
                system_values.append(item.get("content"))
            elif item.get("role") == "user":
                user_values.append(item.get("content"))
        system = system_values[0] if system_values else ""
        user = user_values[-1] if user_values else None
        if "max_tokens" in body and "max_completion_tokens" in body:
            raise ValueError("ambiguous chat output limit")
        max_tokens = body.get("max_completion_tokens", body.get("max_tokens"))
        fmt = body.get("response_format")
        effort = body.get("reasoning_effort")
    elif protocol == "openai_responses":
        system = body.get("instructions", "")
        user = body.get("input")
        max_tokens = body.get("max_output_tokens")
        text = body.get("text")
        fmt = text.get("format") if isinstance(text, dict) else None
        reasoning = body.get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    elif protocol == "anthropic_messages":
        system = body.get("system", "")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
            raise ValueError("messages missing")
        user = messages[-1].get("content")
        max_tokens = body.get("max_tokens")
        output_config = body.get("output_config")
        fmt = output_config.get("format") if isinstance(output_config, dict) else None
        effort = output_config.get("effort") if isinstance(output_config, dict) else None
    else:
        raise ValueError("unsupported LLM protocol")
    if not isinstance(system, str) or not isinstance(user, str):
        raise ValueError("text content missing")
    if type(max_tokens) is not int or max_tokens < 0:
        raise ValueError("max output tokens missing")
    if effort is not None and not isinstance(effort, str):
        raise ValueError("reasoning effort invalid")
    mode = "prompt"
    if fmt is not None:
        if not isinstance(fmt, dict) or fmt.get("type") not in ("json_object", "json_schema"):
            raise ValueError("invalid structured output format")
        mode = fmt["type"]
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") in ("function", "tool"):
        if fmt is not None:
            raise ValueError("ambiguous structured output mode")
        mode = "forced_tool"
        selected = choice.get("function") if protocol == "openai_chat" else choice
        if not isinstance(selected, dict) or not isinstance(selected.get("name"), str):
            raise ValueError("invalid tool choice")
        validate_output_fields(protocol, body, mode, None, selected["name"])
    # Legacy callers compare the entire prompt-only inspection dictionary.
    return {
        **({"structured_output_mode": mode} if mode != "prompt" or include_prompt_mode else {}),
        "model": body.get("model"),
        "max_output_tokens": max_tokens,
        "reasoning_effort": effort,
        "user_content": user,
        "system_prompt": system,
    }


def _counter(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid usage field {name}")
    return value


def _usage_value(usage: Any, primary: str, fallback: str | None = None) -> int:
    if usage is None:
        return 0
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    if primary in usage:
        return _counter(usage[primary], primary)
    if fallback is not None and fallback in usage:
        return _counter(usage[fallback], fallback)
    return 0


def _reasoning_value(usage: Any, details_name: str) -> int:
    if usage is None:
        return 0
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    details = usage.get(details_name)
    if details is not None:
        if not isinstance(details, dict):
            raise ValueError("usage details must be an object")
        if "reasoning_tokens" in details:
            return _counter(details["reasoning_tokens"], "reasoning_tokens")
    if "reasoning_tokens" in usage:
        return _counter(usage["reasoning_tokens"], "reasoning_tokens")
    return 0


def _content_result(
    text: str,
    finish: str,
    truncated: bool,
    raw: bytes,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
) -> DecodedLlmResponse:
    return DecodedLlmResponse(
        raw_text=text,
        finish_reason=finish,
        truncated=truncated,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        content_bytes=len(text.encode("utf-8")),
        wire_bytes=len(raw),
    )


def _safe_reasoning_value(usage: dict[str, Any], details_name: str) -> int:
    try:
        return _reasoning_value(usage, details_name)
    except ValueError:
        return 0


def extract_raw_text_from_envelope(protocol: Protocol, raw_wire_bytes: bytes) -> str | None:
    try:
        body = _loads(raw_wire_bytes)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    if protocol == "openai_chat":
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return None
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return None
        if "role" in message and message.get("role") != "assistant":
            return None
        if message.get("refusal") is not None or message.get("function_call") is not None:
            return None
        tool_calls = message.get("tool_calls")
        if tool_calls is not None and (not isinstance(tool_calls, list) or tool_calls):
            return None
        text = message.get("content")
        return text if isinstance(text, str) and text else None
    if protocol == "openai_responses":
        output = body.get("output")
        if not isinstance(output, list):
            return None
        chunks: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                return None
            item_type = item.get("type")
            if not isinstance(item_type, str) or item_type not in {"message", "reasoning"}:
                return None
            parts = item.get("content", [])
            if not isinstance(parts, list):
                return None
            for part in parts:
                if not isinstance(part, dict) or part.get("type") == "refusal":
                    return None
            if item_type != "message":
                continue
            if item.get("role") != "assistant":
                return None
            for part in parts:
                if part.get("type") == "output_text":
                    text = part.get("text")
                    if not isinstance(text, str):
                        return None
                    chunks.append(text)
        joined = "".join(chunks)
        return joined or None
    if protocol == "anthropic_messages":
        if "role" in body and body.get("role") != "assistant":
            return None
        blocks = body.get("content")
        if not isinstance(blocks, list):
            return None
        chunks = []
        for block in blocks:
            if not isinstance(block, dict):
                return None
            block_type = block.get("type")
            if not isinstance(block_type, str) or block_type not in {
                "text",
                "thinking",
                "redacted_thinking",
            }:
                return None
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    return None
                chunks.append(text)
        joined = "".join(chunks)
        return joined or None
    return None


def safe_utf8_byte_len(text: Any) -> int | None:
    if not isinstance(text, str):
        return None
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def parse_envelope_object(raw_wire_bytes: bytes) -> dict[str, Any]:
    body = _loads(raw_wire_bytes)
    if not isinstance(body, dict):
        raise ValueError("response must be an object")
    return body


def is_truncated_envelope(protocol: Protocol, raw_wire_bytes: bytes) -> bool:
    try:
        body = _loads(raw_wire_bytes)
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    if protocol == "openai_chat":
        choices = body.get("choices")
        return (
            isinstance(choices, list)
            and len(choices) == 1
            and isinstance(choices[0], dict)
            and choices[0].get("finish_reason") == "length"
        )
    if protocol == "openai_responses":
        details = body.get("incomplete_details")
        return (
            body.get("status") == "incomplete"
            and isinstance(details, dict)
            and details.get("reason") == "max_output_tokens"
        )
    if protocol == "anthropic_messages":
        return body.get("stop_reason") == "max_tokens"
    return False


def is_policy_refusal_envelope(protocol: Protocol, raw_wire_bytes: bytes) -> bool:
    try:
        body = _loads(raw_wire_bytes)
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    if protocol == "openai_chat":
        choices = body.get("choices")
        if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            if isinstance(finish_reason, str) and finish_reason in {"content_filter", "refusal"}:
                return True
            message = choice.get("message")
            if isinstance(message, dict) and message.get("refusal") is not None:
                return True
        return False
    if protocol == "openai_responses":
        details = body.get("incomplete_details")
        if (
            body.get("status") == "incomplete"
            and isinstance(details, dict)
            and details.get("reason") == "content_filter"
        ):
            return True
        output = body.get("output")
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict) and isinstance(item.get("content"), list):
                    if any(
                        isinstance(part, dict) and part.get("type") == "refusal"
                        for part in item["content"]
                    ):
                        return True
        return False
    if protocol == "anthropic_messages":
        return body.get("stop_reason") == "refusal"
    return False


def _optional_usage_value(usage: dict[str, Any], *names: str) -> int | None:
    for name in names:
        if name in usage:
            value = usage[name]
            if type(value) is int and value >= 0:
                return value
            return None
    return None


def extract_usage_from_envelope(
    protocol: Protocol, raw_wire_bytes: bytes, *, input_bound: int | None = None
) -> dict[str, int] | None:
    try:
        body = _loads(raw_wire_bytes)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    if protocol == "openai_chat":
        prompt = _optional_usage_value(usage, "prompt_tokens", "input_tokens")
        completion = _optional_usage_value(usage, "completion_tokens", "output_tokens")
        reasoning = _safe_reasoning_value(usage, "completion_tokens_details")
    elif protocol == "openai_responses":
        prompt = _optional_usage_value(usage, "input_tokens")
        completion = _optional_usage_value(usage, "output_tokens")
        reasoning = _safe_reasoning_value(usage, "output_tokens_details")
    elif protocol == "anthropic_messages":
        input_keys = (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
        input_incomplete = not (
            type(usage.get("input_tokens")) is int and usage["input_tokens"] >= 0
        ) or any(
            name in usage and not (type(usage[name]) is int and usage[name] >= 0)
            for name in ("cache_creation_input_tokens", "cache_read_input_tokens")
        )
        parts = [_optional_usage_value(usage, name) for name in input_keys]
        valid_parts = [v for v in parts if v is not None]
        if valid_parts:
            valid_sum = sum(valid_parts)
            if not input_incomplete or (input_bound is not None and valid_sum > input_bound):
                prompt = valid_sum
            else:
                prompt = None
        else:
            prompt = None
        completion = _optional_usage_value(usage, "output_tokens")
        reasoning = _safe_reasoning_value(usage, "output_tokens_details")
    else:
        return None
    recovered: dict[str, int] = {}
    if prompt is not None:
        recovered["prompt_tokens"] = prompt
    if completion is not None:
        recovered["completion_tokens"] = completion
    if recovered:
        recovered["reasoning_tokens"] = reasoning
    return recovered or None


class ToolResponseError(ValueError):
    code = "INVALID_TOOL_RESPONSE"


def _tool_text(calls: Any, expected: str, *, chat: bool) -> str:
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise ToolResponseError("expected exactly one tool call")
    call = calls[0]
    if call.get("type") != ("function" if chat else "tool_use"):
        raise ToolResponseError("invalid tool call type")
    function = call.get("function") if chat else call
    if not expected.strip() or not isinstance(function, dict) or function.get("name") != expected:
        raise ToolResponseError("unexpected tool name")
    args = function.get("arguments" if chat else "input")
    try:
        if chat and not isinstance(args, str):
            raise ValueError
        raw = args if chat else None
        if raw is not None:
            args = _loads(raw.encode("utf-8"))
        if not isinstance(args, dict):
            raise ValueError
        compact = json.dumps(args, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if safe_utf8_byte_len(compact) is None:
            raise ValueError
        # Preserve Chat whitespace and escapes for content-byte accounting.
        return raw if raw is not None else compact
    except (ValueError, RecursionError):
        raise ToolResponseError("expected JSON object arguments") from None


def decode_response(
    protocol: Protocol, raw_wire_bytes: bytes, *, expected_tool_name: str | None = None
) -> DecodedLlmResponse:
    body = _loads(raw_wire_bytes)
    if not isinstance(body, dict):
        raise ValueError("response must be an object")
    if expected_tool_name is not None and protocol == "openai_responses":
        raise ToolResponseError("forced tools unsupported for responses")
    if protocol == "openai_chat":
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError("chat choices missing")
        choice = choices[0]
        finish = choice.get("finish_reason")
        if expected_tool_name is not None:
            if finish != "tool_calls":
                raise ToolResponseError("incomplete chat tool call")
        elif not isinstance(finish, str) or finish not in {"stop", "length"}:
            raise ValueError("chat response has invalid finish reason")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ValueError("chat message missing")
        if "role" in message and message.get("role") != "assistant":
            raise ValueError("chat message is not assistant output")
        if message.get("refusal") is not None:
            raise ValueError("chat response refused")
        tool_calls = message.get("tool_calls")
        if message.get("function_call") is not None:
            raise ValueError("chat response contains function call")
        text = message.get("content")
        if expected_tool_name is not None:
            if text not in (None, ""):
                raise ToolResponseError("mixed chat text and tool call")
            text = _tool_text(tool_calls, expected_tool_name, chat=True)
        elif tool_calls is not None and (not isinstance(tool_calls, list) or tool_calls):
            raise ValueError("chat response contains tool calls")
        if text is None and finish == "length":
            text = ""
        if not isinstance(text, str):
            raise ValueError("chat response content is invalid")
        if finish == "stop" and not text:
            raise ValueError("chat response has no text")
        usage = body.get("usage")
        return _content_result(
            text,
            finish,
            finish == "length",
            raw_wire_bytes,
            _usage_value(usage, "prompt_tokens", "input_tokens"),
            _usage_value(usage, "completion_tokens", "output_tokens"),
            _reasoning_value(usage, "completion_tokens_details"),
        )
    if protocol == "openai_responses":
        status = body.get("status")
        if not isinstance(status, str) or status not in {"completed", "incomplete"}:
            raise ValueError("responses response has invalid status")
        output = body.get("output")
        if not isinstance(output, list):
            raise ValueError("responses output is invalid")
        truncated = status == "incomplete"
        if truncated:
            details = body.get("incomplete_details")
            if not isinstance(details, dict) or details.get("reason") != "max_output_tokens":
                raise ValueError("responses response is incomplete")
        chunks: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                raise ValueError("responses output item is invalid")
            item_type = item.get("type")
            if not isinstance(item_type, str) or item_type not in {"message", "reasoning"}:
                raise ValueError("responses output item type is unsupported")
            parts = item.get("content", [])
            if parts is None or not isinstance(parts, list):
                raise ValueError("responses content is invalid")
            for part in parts:
                if not isinstance(part, dict):
                    raise ValueError("responses content part is invalid")
                if part.get("type") == "refusal":
                    raise ValueError("responses response refused")
            if item_type != "message":
                continue
            if item.get("role") != "assistant":
                raise ValueError("responses message is not assistant output")
            if "status" in item:
                msg_status = item.get("status")
                allowed_msg_status = {"completed", "incomplete"} if truncated else {"completed"}
                if not isinstance(msg_status, str) or msg_status not in allowed_msg_status:
                    raise ValueError("responses message status is invalid")
            for part in parts:
                part_type = part.get("type")
                if not isinstance(part_type, str):
                    raise ValueError("responses content part type is invalid")
                if part_type == "output_text":
                    text = part.get("text")
                    if not isinstance(text, str):
                        raise ValueError("responses output text is invalid")
                    chunks.append(text)
        text = "".join(chunks)
        if not truncated and not text:
            raise ValueError("responses response has no assistant text")
        usage = body.get("usage")
        return _content_result(
            text,
            "incomplete" if truncated else "completed",
            truncated,
            raw_wire_bytes,
            _usage_value(usage, "input_tokens"),
            _usage_value(usage, "output_tokens"),
            _reasoning_value(usage, "output_tokens_details"),
        )
    if protocol != "anthropic_messages":
        raise ValueError("unsupported LLM protocol")
    if "role" in body and body.get("role") != "assistant":
        raise ValueError("messages response is not assistant output")
    stop = body.get("stop_reason")
    blocks = body.get("content")
    chunks: list[str] = []
    if expected_tool_name is not None:
        if stop != "tool_use":
            raise ToolResponseError("incomplete messages tool call")
        chunks.append(_tool_text(blocks, expected_tool_name, chat=False))
        blocks = []
    elif not isinstance(stop, str) or stop not in {"end_turn", "stop_sequence", "max_tokens"}:
        raise ValueError("messages response has invalid stop reason")
    if not isinstance(blocks, list):
        raise ValueError("messages content missing")
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("messages content block is invalid")
        block_type = block.get("type")
        if not isinstance(block_type, str) or block_type not in {
            "text",
            "thinking",
            "redacted_thinking",
        }:
            raise ValueError("messages content block type is unsupported")
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError("messages text is invalid")
            chunks.append(text)
    text = "".join(chunks)
    truncated = stop == "max_tokens"
    if not truncated and not text:
        raise ValueError("messages response has no text")
    usage = body.get("usage")
    if (
        isinstance(usage, dict)
        and "input_tokens" not in usage
        and ("cache_creation_input_tokens" in usage or "cache_read_input_tokens" in usage)
    ):
        raise ValueError("messages usage missing input_tokens")
    input_tokens = sum(
        _usage_value(usage, name)
        for name in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    )
    return _content_result(
        text,
        "max_tokens" if truncated else "stop",
        truncated,
        raw_wire_bytes,
        input_tokens,
        _usage_value(usage, "output_tokens"),
        _reasoning_value(usage, "output_tokens_details"),
    )


def normalize_endpoint_url(base_url: str, endpoint_path: str) -> str:
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid endpoint URL")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("endpoint URL contains forbidden components")
    path = "/" + endpoint_path.lstrip("/")
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    return f"{parsed.scheme}://{parsed.netloc}{base_path}{path}"
