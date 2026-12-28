"""Frozen structured-output choices, provider schemas and safe gateway diagnostics."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Literal, get_args

from pydantic import BaseModel

from . import llm_protocol as wire
from .llm_protocol import StructuredOutputMode as StructuredOutputMode


@dataclass(frozen=True)
class ProtocolErrorInfo:
    category: str
    parameter: str | None = None

    @property
    def downgrade_eligible(self) -> bool:
        return self.category == "unsupported_parameter" and self.parameter in _PARAMETERS


@dataclass(frozen=True, kw_only=True)
class StructuredOutputProfile:
    preferred_mode: StructuredOutputMode
    fallback_mode: StructuredOutputMode | None = None
    schema_name: str
    schema_version: str
    tool_name: str | None = None
    rejected_parameter: str | None = None

    def __post_init__(self) -> None:
        modes = (self.preferred_mode, self.fallback_mode)
        allowed = get_args(StructuredOutputMode)
        if (
            self.preferred_mode not in allowed
            or self.preferred_mode == self.fallback_mode
            or (self.fallback_mode is not None and self.fallback_mode not in allowed)
        ):
            raise ValueError("invalid structured output modes")
        if not self.schema_version or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.schema_name):
            raise ValueError("invalid schema identity")
        if "forced_tool" in modes and not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,64}", self.tool_name or ""
        ):
            raise ValueError("invalid tool name")

    def after_rejection(
        self, error: ProtocolErrorInfo, *, request: wire.PreparedLlmRequest | None = None
    ) -> StructuredOutputProfile | None:
        """Consume one fallback. Optional request fields require evidence on the wire."""
        if not error.downgrade_eligible or self.fallback_mode is None or error.parameter is None:
            return None
        param = error.parameter
        mode = self.fallback_mode
        if request is not None:
            info = wire.inspect_request(
                request.protocol, request.body_bytes, include_prompt_mode=True
            )
            if info["structured_output_mode"] != self.preferred_mode:
                return None
            if param != "json_schema":
                field = wire.parse_envelope_object(request.body_bytes)
                for part in param.split("."):
                    if not isinstance(field, dict) or part not in field:
                        return None
                    field = field[part]
        elif param not in ("json_schema", "tools", "tool_choice"):
            # Only these fields are implied by the mode across compatible protocols.
            return None

        if param == "json_schema":
            if self.preferred_mode != "json_schema":
                return None
        elif param in ("response_format", "text.format", "output_config", "output_config.format"):
            if mode not in ("forced_tool", "prompt"):
                return None
        elif param in ("tools", "tool_choice"):
            if self.preferred_mode != "forced_tool" or mode not in ("json_object", "prompt"):
                return None
        else:
            # Keep the output contract when only a request option was rejected.
            mode = self.preferred_mode
        if request is not None and (request.protocol, mode) in (
            ("openai_responses", "forced_tool"),
            ("anthropic_messages", "json_object"),
        ):
            return None
        return replace(self, preferred_mode=mode, fallback_mode=None, rejected_parameter=param)


def check_schema_complexity(
    schema: dict[str, Any], *, protocol: wire.Protocol, max_anyof: int = 16
) -> None:
    """Count union sites in the serialized schema, counting shared definitions once."""
    if protocol not in get_args(wire.Protocol):
        raise ValueError("unsupported LLM protocol")

    def count(node: dict[str, Any]) -> int:
        branches = node.get("anyOf", [])
        is_type_union = isinstance(node.get("type"), list) and len(node["type"]) > 1
        total = int(bool(branches)) + int(is_type_union) + sum(count(child) for child in branches)
        for key in ("$defs", "properties"):
            total += sum(count(child) for child in node.get(key, {}).values())
        return total + (count(node["items"]) if "items" in node else 0)

    if protocol == "anthropic_messages" and count(schema) > max_anyof:
        raise ValueError("schema exceeds provider union limit")


_DISCRIMINATORS = ("statement_type", "kind", "type", "op", "action", "role")


def _property_order(name: str) -> tuple[int, str]:
    priority = _DISCRIMINATORS.index(name) if name in _DISCRIMINATORS else len(_DISCRIMINATORS)
    return priority, name


def project_provider_schema(
    model_cls: type[BaseModel],
    *,
    protocol: wire.Protocol,
    preserve_defs: bool = True,
    max_unions: int = 16,
) -> dict[str, Any]:
    """Use the common strict subset. Application validators still enforce bounds and semantics."""
    if protocol not in get_args(wire.Protocol):
        raise ValueError("unsupported LLM protocol")
    root = model_cls.model_json_schema(mode="validation")
    definitions = {f"#/$defs/{name}": value for name, value in root.get("$defs", {}).items()}

    projected_defs = {}

    def project(node: dict[str, Any], stack: tuple[str, ...] = ()) -> dict[str, Any]:
        if ref := node.get("$ref"):
            if ref in stack or ref not in definitions:
                raise ValueError("recursive or unknown schema reference")
            if not preserve_defs:
                return project(definitions[ref], (*stack, ref))
            name = ref.removeprefix("#/$defs/")
            if name not in projected_defs:
                projected_defs[name] = project(definitions[ref], (*stack, ref))
            return {"$ref": ref}
        if branches := node.get("anyOf") or node.get("oneOf"):
            options = [project(branch, stack) for branch in branches]
            if len(options) == 2 and {"type": "null"} in options:
                primitive = options[0] if options[1] == {"type": "null"} else options[1]
                if primitive.get("type") in ("integer", "number", "boolean", "string"):
                    nullable = {"type": [primitive["type"], "null"]}
                    if "enum" in primitive:
                        nullable["enum"] = [*primitive["enum"], None]
                    return nullable
            return {"anyOf": options}
        kind = node.get("type")
        if kind == "object":
            if "properties" not in node:
                raise ValueError("open mappings cannot be projected")
            # Pydantic already encodes nullable annotations as unions. A default
            # such as [] or False permits omission, but does not permit null.
            properties = {
                name: project(node["properties"][name], stack)
                for name in sorted(node["properties"], key=_property_order)
            }
            return {
                "additionalProperties": False,
                "properties": properties,
                "required": list(properties),
                "type": "object",
            }
        if kind == "array":
            return {"items": project(node.get("items", {}), stack), "type": "array"}
        if kind not in ("integer", "number", "string", "boolean", "null"):
            raise ValueError("unsupported schema type")
        result = {}
        if "enum" in node:
            result["enum"] = node["enum"]
        elif "const" in node:
            result["enum"] = [node["const"]]
        result["type"] = kind
        return result

    schema = project(root)
    if schema.get("type") != "object":
        raise ValueError("structured output requires an object root")
    if projected_defs:
        schema["$defs"] = projected_defs
    check_schema_complexity(schema, protocol=protocol, max_anyof=max_unions)
    return schema


def canonical_schema_json(schema: dict[str, Any]) -> str:
    return json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def schema_is_closed_object(schema: dict[str, Any]) -> bool:
    """Reject untyped/open objects and numeric 0/1 substitutions for booleans."""

    def check(node: Any, defs: dict[str, Any], depth: int = 0) -> bool:
        if depth > 32 or not isinstance(node, dict):
            return False
        if "$ref" in node:
            ref = node["$ref"]
            return isinstance(ref, str) and ref.startswith("#/$defs/") and ref[8:] in defs
        if "anyOf" in node:
            branches = node["anyOf"]
            return (
                isinstance(branches, list)
                and bool(branches)
                and all(check(b, defs, depth + 1) for b in branches)
            )
        kind = node.get("type")
        if kind == "object":
            props = node.get("properties")
            req = node.get("required")
            if (
                node.get("additionalProperties") is not False
                or not isinstance(props, dict)
                or not isinstance(req, list)
                or req != list(props)
            ):
                return False
            return all(check(child, defs, depth + 1) for child in props.values())
        if kind == "array":
            return check(node.get("items"), defs, depth + 1)
        if isinstance(kind, list):
            return bool(kind) and all(
                t in ("integer", "number", "string", "boolean", "null") for t in kind
            )
        return kind in ("integer", "number", "string", "boolean", "null")

    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return False
    defs = schema.get("$defs", {})
    if not isinstance(defs, dict):
        return False
    return all(check(d, defs, 1) for d in defs.values()) and check(schema, defs, 0)


@dataclass(frozen=True)
class DecoderSpec:
    protocol: wire.Protocol
    mode: StructuredOutputMode
    schema_name: str
    schema_version: str
    expected_tool_name: str | None
    schema_sha256: str | None = None

    def decode(self, raw_wire_bytes: bytes) -> wire.DecodedLlmResponse:
        return wire.decode_response(
            self.protocol, raw_wire_bytes, expected_tool_name=self.expected_tool_name
        )


def prepare_structured_request(
    *,
    protocol: wire.Protocol,
    model: str,
    system_prompt: str,
    user_content: str,
    max_output_tokens: int,
    profile: StructuredOutputProfile,
    model_cls: type[BaseModel] | None = None,
    temperature: float = 0.0,
    reasoning_effort: str | None = None,
    auth_mode: wire.AuthMode | None = None,
    anthropic_version: str | None = None,
    thinking_mode: Literal["adaptive", "disabled"] | None = None,
    disable_thinking: bool = False,
    use_max_completion_tokens: bool = False,
) -> tuple[wire.PreparedLlmRequest, DecoderSpec]:
    """Serialize once. Capacity, reservation and dispatch consume prepared.body_bytes."""
    rejected = profile.rejected_parameter
    if rejected == "thinking":
        thinking_mode = None
        disable_thinking = False
    elif rejected == "max_completion_tokens":
        use_max_completion_tokens = False
    elif rejected in ("reasoning_effort", "output_config", "output_config.format"):
        reasoning_effort = None
    mode = profile.preferred_mode
    schema = None
    if mode in ("json_schema", "forced_tool"):
        if model_cls is None:
            raise ValueError("missing wire model")
        schema = project_provider_schema(model_cls, protocol=protocol)
    tool = profile.tool_name if mode == "forced_tool" else None
    prepared = wire.prepare_request(
        protocol=protocol,
        model=model,
        system_prompt=system_prompt,
        user_content=user_content,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        auth_mode=auth_mode,
        anthropic_version=anthropic_version,
        thinking_mode=thinking_mode,
        disable_thinking=disable_thinking or thinking_mode == "disabled",
        use_max_completion_tokens=use_max_completion_tokens,
        structured_output_mode=mode,
        schema_name=profile.schema_name,
        schema=schema,
        tool_name=tool,
    )
    schema_digest = (
        sha256(canonical_schema_json(schema).encode("utf-8")).hexdigest()
        if schema is not None
        else None
    )
    return prepared, DecoderSpec(
        protocol, mode, profile.schema_name, profile.schema_version, tool, schema_digest
    )


_PARAMETERS = (
    "response_format",
    "json_schema",
    "output_config",
    "tool_choice",
    "thinking",
    "max_completion_tokens",
    "text.format",
    "output_config.format",
    "tools",
    "reasoning_effort",
)
_PARAM = "(?:" + "|".join(map(re.escape, _PARAMETERS)) + ")"
_UNSUPPORTED = re.compile(
    rf"(?:(?:unsupported(?: (?:parameter|feature|argument|field))?[: ]+"
    rf"|(?:this |the )?model (?:does not|doesnt) support )({_PARAM})"
    rf"|(?:the )?(?:(?:unsupported |invalid )?parameter[: ]+)?({_PARAM})"
    r"(?: of type json_schema)? (?:is )?(?:not supported|unsupported))"
    r"(?: (?:by|for|on|with) (?:this |the )?(?:model|provider|endpoint)(?: [\w/-]+)?)?[.!]?",
    re.ASCII,
)
_ERROR_LIMIT = 8192


def classify_protocol_error(status_code: int, raw_body: bytes | str) -> ProtocolErrorInfo:
    """Only trust explicit rejections in bounded gateway error fields. Never retain text."""
    if status_code in (401, 403):
        return ProtocolErrorInfo("auth")
    if status_code == 429:
        return ProtocolErrorInfo("quota")
    if 500 <= status_code < 600:
        return ProtocolErrorInfo("server")
    unknown = ProtocolErrorInfo("unknown")
    if status_code not in (400, 422) or len(raw_body) > _ERROR_LIMIT:
        return unknown
    try:
        text = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else raw_body
        if len(text.encode()) > _ERROR_LIMIT:
            return unknown
        text = text.strip()
        if text.startswith(("{", "[")):
            body = wire.parse_envelope_object(text.encode())
        else:
            body = {"message": text}
    except (ValueError, RecursionError):
        return unknown
    inner = body.get("error", {})
    if isinstance(inner, str):
        inner = {"message": inner}
    malformed = not isinstance(inner, dict)
    raw_texts: list[str] = []
    status_codes: set[int] = set()
    nested_codes: list[str] = []

    def scan_envelope(obj: Any, depth: int = 0) -> None:
        nonlocal malformed
        if depth > 6:
            malformed = True
            return
        if isinstance(obj, dict):
            if len(obj) > 64:
                malformed = True
                return
            is_top_diag = obj is body or obj is inner
            for k, v in obj.items():
                key_lower = k.lower()
                if key_lower in ("status", "status_code", "http_status"):
                    if type(v) is int:
                        status_codes.add(v)
                    elif isinstance(v, str) and len(v) <= 3 and v.isascii() and v.isdigit():
                        status_codes.add(int(v))
                    elif v is not None:
                        malformed = True
                elif key_lower in ("code", "error_code"):
                    if type(v) is int:
                        status_codes.add(v)
                    elif isinstance(v, str) and v:
                        raw_texts.append(v.lower())
                        if v.isascii() and v.isdigit():
                            if len(v) <= 3:
                                status_codes.add(int(v))
                            else:
                                malformed = True
                        elif not is_top_diag:
                            nested_codes.append(v.lower())
                    elif v is not None:
                        malformed = True
                elif isinstance(v, str) and v:
                    raw_texts.append(v.lower())
                elif isinstance(v, (dict, list)):
                    scan_envelope(v, depth + 1)
        elif isinstance(obj, list):
            if len(obj) > 20:
                malformed = True
                return
            for item in obj:
                if isinstance(item, str) and item:
                    raw_texts.append(item.lower())
                elif isinstance(item, (dict, list)):
                    scan_envelope(item, depth + 1)

    scan_envelope(body)
    if any(
        code not in ("unsupported_parameter", "unsupported_feature", "invalid_request_error")
        for code in nested_codes
    ):
        malformed = True
    if 429 in status_codes:
        return ProtocolErrorInfo("quota")
    if status_codes & {401, 403}:
        return ProtocolErrorInfo("auth")
    if any(500 <= code < 600 for code in status_codes):
        return ProtocolErrorInfo("server")
    if any(code not in (400, 422) for code in status_codes):
        return unknown
    fields = []
    known_diag_keys = (
        "message",
        "detail",
        "code",
        "error_code",
        "type",
        "error_type",
        "param",
    )
    for envelope in (body, inner if not malformed else {}):
        for key in known_diag_keys:
            value = envelope.get(key)
            if isinstance(value, str) and value:
                fields.append((key, value.lower()))
            elif value is not None and not isinstance(value, str):
                malformed = True
    diagnostic = "\n".join(raw_texts)
    if re.search(r"quota|budget|rate.limit|credit|billing|balance", diagnostic):
        return ProtocolErrorInfo("quota")
    if re.search(r"unauthorized|forbidden|auth|permission|api.key", diagnostic):
        return ProtocolErrorInfo("auth")
    if re.search(
        r"invalid[_ ](?:json[_ ])?schema|invalid[_ ]response_format"
        r"|schema.{0,30}(?:invalid|validation|complex|compilation)"
        r"|additionalproperties|unsupported (?:keyword|constraint)|\.schema\b"
        r"|json_schema (?:keyword|property|constraint|field|type)\b",
        diagnostic,
    ):
        return ProtocolErrorInfo("invalid_schema")
    if malformed or re.search(
        r"timeout|timed.out|context.length|too.many.tokens|\?"
        r"|\b(?:maybe|possibly|if|whether|might|not unsupported|or)\b",
        diagnostic,
    ):
        return unknown
    names = set()
    confirmed = False
    for key, value in fields:
        if key == "param":
            names.add(value)
        elif key in ("message", "detail"):
            normalized = " ".join(re.sub(r"['\"`]", "", value).split())
            match = _UNSUPPORTED.fullmatch(normalized)
            if not match:
                return unknown
            names.add(match[1] or match[2])
            confirmed = True
        elif value in ("unsupported_parameter", "unsupported_feature"):
            confirmed = True
        elif key in ("code", "error_code"):
            if value not in ("invalid_request_error", "400", "422"):
                return unknown
        elif value not in ("invalid_request_error", "bad_request_error", "error"):
            return unknown
    if confirmed and len(names) == 1 and names.issubset(_PARAMETERS):
        return ProtocolErrorInfo("unsupported_parameter", names.pop())
    return unknown
