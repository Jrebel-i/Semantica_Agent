import json
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256

import pytest

from semantica_agent.core.llm_protocol import ToolResponseError, decode_response, inspect_request
from semantica_agent.core.structured_output import (
    StructuredOutputProfile,
    check_schema_complexity,
    classify_protocol_error,
    prepare_structured_request,
    project_provider_schema,
)
from semantica_agent.modules.distillation.semantic_wire import Stage2ExtractWireV3
from semantica_agent.modules.documents.semantic_wire import (
    KnowledgeExtractWireV3,
    KnowledgeRepairWireV3,
    Stage1ExtractWireV3,
    Stage1RepairWireV3,
)
from semantica_agent.modules.operations.model_policy import (
    ModelSpec,
    check_output_budget_split,
    stage_thinking_policy,
)
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.contracts import ReduceRelationResponse
from semantica_agent.semantic_audit.wire import AuditWireV3, CrossAuditWireV3, InventoryWireV3

PROTOCOLS = ("openai_chat", "openai_responses", "anthropic_messages")
PROFILE = StructuredOutputProfile(
    preferred_mode="json_schema",
    fallback_mode="json_object",
    schema_name="extract",
    schema_version="v3",
    tool_name="submit",
)


def prepare(protocol, profile=PROFILE, model_cls=Stage1ExtractWireV3, **options):
    return prepare_structured_request(
        protocol=protocol,
        model="route",
        system_prompt="Return JSON",
        user_content="证据",
        max_output_tokens=77,
        profile=profile,
        model_cls=model_cls,
        anthropic_version="2023-06-01",
        **options,
    )


def assert_closed(schema, defs=None):
    if defs is None:
        defs = schema.get("$defs", {})
        for definition in defs.values():
            assert_closed(definition, defs)
    if "$ref" in schema:
        assert schema["$ref"].startswith("#/$defs/") and schema["$ref"][8:] in defs
        return
    assert not set(schema).intersection({"oneOf", "discriminator", "title", "default", "examples"})
    if "anyOf" in schema:
        for item in schema["anyOf"]:
            assert_closed(item, defs)
    elif schema["type"] == "object":
        assert schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])
        for child in schema["properties"].values():
            assert_closed(child, defs)
    elif schema["type"] == "array":
        assert_closed(schema["items"], defs)


def _count_unions(node):
    branches = node.get("anyOf", [])
    is_type_union = isinstance(node.get("type"), list) and len(node["type"]) > 1
    total = int(bool(branches)) + int(is_type_union) + sum(_count_unions(c) for c in branches)
    for key in ("$defs", "properties"):
        total += sum(_count_unions(c) for c in node.get(key, {}).values())
    return total + (_count_unions(node["items"]) if "items" in node else 0)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "model",
    [
        Stage1ExtractWireV3,
        Stage1RepairWireV3,
        KnowledgeExtractWireV3,
        KnowledgeRepairWireV3,
        InventoryWireV3,
        AuditWireV3,
        CrossAuditWireV3,
        Stage2ExtractWireV3,
        ReduceRelationResponse,
    ],
)
def test_closed_wire_projection(protocol, model):
    if protocol == "anthropic_messages" and model is Stage2ExtractWireV3:
        with pytest.raises(ValueError, match="union"):
            project_provider_schema(model, protocol=protocol)
        with pytest.raises(ValueError, match="union"):
            prepare(protocol, model_cls=model)
        return
    schema = project_provider_schema(model, protocol=protocol)
    assert_closed(schema)
    assert schema["$defs"]
    if protocol == "anthropic_messages":
        assert _count_unions(schema) <= 16
    assert json.dumps(schema) == json.dumps(project_provider_schema(model, protocol=protocol))

    def resolve(node):
        return schema["$defs"][node["$ref"][8:]]

    if model is Stage2ExtractWireV3:
        claim = resolve(schema["properties"]["claims"]["items"])["properties"]
        branches = [resolve(branch) for branch in claim["rule"]["anyOf"]]
        assert all(branch["required"][0] == "statement_type" for branch in branches)
        assert len(branches) == 2
        enum_sets = [set(branch["properties"]["statement_type"]["enum"]) for branch in branches]
        assert enum_sets[0].isdisjoint(enum_sets[1])
        assert (enum_sets[0] | enum_sets[1]) >= {"scenario", "formula"}
        assert {"type": "null"} in claim["mention_ids"]["anyOf"]
        assert claim["source_evidence_refs"]["type"] == "array"
    elif model is Stage1ExtractWireV3:
        source = resolve(schema["properties"]["sources"]["items"])["properties"]
        assert source["skip_reason"]["type"] == ["string", "null"]
        assert resolve(source["claims"]["items"])["properties"]["temporal_change"] == {
            "type": "boolean"
        }


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_native_schema_and_reasoning_share_prepared_bytes(protocol):
    options = dict(
        reasoning_effort="medium", thinking_mode="adaptive", use_max_completion_tokens=True
    )
    req, decoder = prepare(protocol, **options)
    assert req.body_bytes == prepare(protocol, **options)[0].body_bytes
    assert req.request_sha256 == sha256(req.body_bytes).hexdigest()
    assert decoder.mode == "json_schema" and decoder.expected_tool_name is None
    body = json.loads(req.body_bytes)
    info = inspect_request(protocol, req.body_bytes)
    assert info["structured_output_mode"] == decoder.mode
    assert info["max_output_tokens"] == 77 and info["reasoning_effort"] == "medium"
    schema = project_provider_schema(Stage1ExtractWireV3, protocol=protocol)
    definition = dict(name="extract", strict=True, schema=schema)
    if protocol == "openai_chat":
        assert "max_tokens" not in body and body["max_completion_tokens"] == 77
        assert body["response_format"] == dict(type="json_schema", json_schema=definition)
    elif protocol == "openai_responses":
        assert body["text"]["format"] == dict(type="json_schema", **definition)
        assert body["max_output_tokens"] == 77
    else:
        assert body["output_config"] == dict(
            effort="medium", format=dict(type="json_schema", schema=schema)
        )
        assert body["thinking"] == {"type": "adaptive"}


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_only_one_confirmed_downgrade_and_stable_replay(protocol):
    profile = replace(
        PROFILE, fallback_mode="forced_tool" if protocol == "anthropic_messages" else "json_object"
    )
    with pytest.raises(FrozenInstanceError):
        profile.preferred_mode = "prompt"
    assert profile.after_rejection(classify_protocol_error(429, "unsupported json_schema")) is None
    error = classify_protocol_error(422, "unsupported json_schema")
    fallback = profile.after_rejection(error)
    assert fallback.after_rejection(error) is None
    first, _ = prepare(protocol, profile)
    second, decoder = prepare(protocol, fallback)
    assert first.request_sha256 != second.request_sha256
    assert second.body_bytes == prepare(protocol, profile.after_rejection(error))[0].body_bytes
    assert inspect_request(protocol, second.body_bytes)["structured_output_mode"] == decoder.mode
    if protocol != "anthropic_messages":
        body = json.loads(second.body_bytes)
        assert (
            body["response_format"] if protocol == "openai_chat" else body["text"]["format"]
        ) == {"type": "json_object"}
    prompt, _ = prepare(protocol, replace(PROFILE, preferred_mode="prompt", fallback_mode=None))
    assert (
        inspect_request(protocol, prompt.body_bytes, include_prompt_mode=True)[
            "structured_output_mode"
        ]
        == "prompt"
    )
    assert not set(json.loads(prompt.body_bytes)).intersection(
        {"response_format", "output_config", "text", "tools"}
    )


@pytest.mark.parametrize("protocol", ["openai_chat", "anthropic_messages"])
@pytest.mark.parametrize(
    "case",
    ["valid", "multiple", "mixed", "wrong", "truncated", "missing", "array", "empty", "string"],
)
def test_forced_tool_envelopes(protocol, case):
    req, decoder = prepare(
        protocol, replace(PROFILE, preferred_mode="forced_tool", fallback_mode="prompt")
    )
    body = json.loads(req.body_bytes)
    assert inspect_request(protocol, req.body_bytes)["structured_output_mode"] == "forced_tool"
    assert len(body["tools"]) == 1
    name = "other" if case == "wrong" else "submit"
    args = [] if case == "array" else {"value": "中文"}
    count = 2 if case == "multiple" else 0 if case == "empty" else 1
    if protocol == "openai_chat":
        assert body["tool_choice"] == dict(type="function", function=dict(name="submit"))
        assert_closed(body["tools"][0]["function"]["parameters"])
        function = dict(name=name)
        if case != "missing":
            function["arguments"] = json.dumps("string" if case == "string" else args)
        message = dict(
            content="extra" if case == "mixed" else None,
            tool_calls=[dict(type="function", function=function)] * count,
        )
        envelope = dict(
            choices=[
                dict(
                    message=message, finish_reason="length" if case == "truncated" else "tool_calls"
                )
            ]
        )
    else:
        assert body["tool_choice"] == dict(type="tool", name="submit")
        assert_closed(body["tools"][0]["input_schema"])
        block = dict(type="tool_use", name=name)
        if case != "missing":
            block["input"] = json.dumps(args) if case == "string" else args
        blocks = [block] * count
        if case == "mixed":
            blocks.append(dict(type="text", text="extra"))
        envelope = dict(
            stop_reason="max_tokens" if case == "truncated" else "tool_use", content=blocks
        )
    raw = json.dumps(dict(envelope, usage=dict(input_tokens=4, output_tokens=9))).encode()
    with pytest.raises(ValueError):
        decode_response(protocol, raw)
    if case == "valid":
        result = decoder.decode(raw)
        assert json.loads(result.raw_text) == args
        assert result.content_bytes == len(result.raw_text.encode()) and result.wire_bytes == len(
            raw
        )
        assert (result.input_tokens, result.output_tokens) == (4, 9)
    else:
        with pytest.raises(ToolResponseError):
            decoder.decode(raw)


@pytest.mark.parametrize(
    "args", [{"x": 1}, '{"x":Infinity}', '{"x":', '{"x":1,"x":2}', '{"x":NaN}', "null", "[]"]
)
def test_bad_chat_arguments(args):
    call = dict(type="function", function=dict(name="submit", arguments=args))
    raw = json.dumps(
        dict(choices=[dict(finish_reason="tool_calls", message=dict(tool_calls=[call]))])
    ).encode()
    with pytest.raises(ToolResponseError):
        decode_response("openai_chat", raw, expected_tool_name="submit")


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize(
    "param",
    [
        "response_format",
        "json_schema",
        "output_config",
        "tool_choice",
        "thinking",
        "max_completion_tokens",
        "text.format",
    ],
)
def test_safe_rejections(status, param):
    for raw in [
        f"Unsupported parameter: '{param}'",
        f"`{param}` is not supported by this model",
        json.dumps(
            dict(error=dict(code="unsupported_parameter", param=param), request_id="private")
        ).encode(),
    ]:
        info = classify_protocol_error(status, raw)
        assert info.downgrade_eligible and info.parameter == param
        assert "private" not in repr(info)


@pytest.mark.parametrize(
    "status,raw",
    [
        *[(status, "unsupported thinking") for status in (401, 403, 408, 429, 500, 503, 504)],
        (422, "budget exceeded: unsupported thinking"),
        (422, "insufficient_quota: unsupported json_schema"),
        (400, "Invalid schema for response_format: unsupported json_schema"),
        (400, "invalid json_schema: unsupported response_format"),
        (400, "unsupported keyword in response_format"),
        (422, "unsupported thinking_timeout"),
        (400, "unsupported other parameter: response_format"),
        (400, "quoted user input: unsupported thinking"),
        (422, "unsupported json_schema keyword minItems"),
        (422, '{"error":"unsupported thinking","code":"quota_exceeded"}'),
        (400, "maybe unsupported thinking"),
        (
            400,
            '{"error":{"param":"thinking","code":"invalid_json_schema",'
            '"message":"unsupported thinking"}}',
        ),
        (422, '{"error":{"message":"bad request"},"input":"unsupported thinking"}'),
        (422, '{"error":"unsupported thinking","error":"private"}'),
        (400, b"unsupported thinking\xff"),
        (400, "unsupported thinking" + " " * 8192),
        (400, "unsupported thinking and unsupported json_schema"),
        (422, "response_format"),
    ],
)
def test_fail_closed(status, raw):
    info = classify_protocol_error(status, raw)
    assert not info.downgrade_eligible and info.parameter is None


@pytest.mark.parametrize(
    "raw,category",
    [
        ('{"type":"budget_exceeded","error":{"message":"unsupported thinking"}}', "quota"),
        ('{"error":{"message":"unsupported thinking","error_code":"budget_exceeded"}}', "quota"),
        ('{"status":429,"error":{"message":"unsupported thinking"}}', "quota"),
        ('{"status":"429","error":{"message":"unsupported thinking"}}', "quota"),
        ('{"error":{"message":"unsupported thinking","details":["budget_exceeded"]}}', "quota"),
        ('{"error":{"message":"unsupported thinking","cause":{"error_code":"429"}}}', "quota"),
        ('{"status":"²","error":{"message":"unsupported thinking"}}', "unknown"),
        (
            '{"error":{"message":"unsupported thinking","details":['
            + ",".join(['"x"'] * 25)
            + "]}}",
            "unknown",
        ),
        (
            '{"error":{"message":"unsupported thinking","cause":{"error_code":"custom_denied"}}}',
            "unknown",
        ),
        (
            '{"error":{"message":"unsupported thinking"},"cause":{"error_code":"custom_denied"}}',
            "unknown",
        ),
        (
            '{"error":{"message":"unsupported thinking"},"cause":{"code":"custom_denied"}}',
            "unknown",
        ),
        (
            '{"error":{"message":"unsupported thinking"},"status":"' + "9" * 4301 + '"}',
            "unknown",
        ),
        (
            '{"error":{"message":"unsupported thinking","cause":{"error_code":"'
            + "9" * 4301
            + '"}}}',
            "unknown",
        ),
        (
            json.dumps(
                {
                    "error": {"message": "unsupported thinking"},
                    "child": {str(i): 0 for i in range(65)},
                }
            ),
            "unknown",
        ),
        (
            json.dumps(
                {
                    "error": {"message": "unsupported thinking"},
                    "child": {"a": {"b": {"c": {"d": {"e": {"f": {}}}}}}},
                }
            ),
            "unknown",
        ),
        ('{"error":{"message":"unsupported thinking","detail":"budget_exceeded"}}', "quota"),
        ('{"error_type":"rate_limit","error":{"message":"unsupported thinking"}}', "quota"),
        ('{"detail":"authentication failed","error":"unsupported thinking"}', "auth"),
        (
            '{"error":{"code":"unsupported_parameter","param":"json_schema",'
            '"message":"Schema is too complex for compilation."}}',
            "invalid_schema",
        ),
        (
            '{"error":{"code":"unsupported_parameter","param":"thinking","message":"private"}}',
            "unknown",
        ),
        ('{"message":"unsupported thinking","error":{"detail":"unsupported tools"}}', "unknown"),
    ],
)
def test_conflicting_diagnostics(raw, category):
    info = classify_protocol_error(422, raw)
    assert info.category == category and not info.downgrade_eligible


@pytest.mark.parametrize(
    "thinking,effort", [(None, "low"), ("adaptive", "low"), ("disabled", None)]
)
def test_anthropic_fallback_effort(thinking, effort):
    profile = replace(PROFILE, fallback_mode="forced_tool")
    fallback = profile.after_rejection(classify_protocol_error(422, "unsupported json_schema"))
    for mode in (profile, fallback):
        request, _ = prepare(
            "anthropic_messages", mode, reasoning_effort="low", thinking_mode=thinking
        )
        assert (
            inspect_request(request.protocol, request.body_bytes)["reasoning_effort"]
            == request.reasoning_effort
            == effort
        )


@pytest.mark.parametrize(
    "stage,stage2,role,authorized,reserve",
    [
        ("extract", False, "primary", 16000, 4000),
        ("repair", False, "primary", 16000, 4000),
        ("inventory", False, "verifier_1", 3200, 800),
        ("audit", False, "verifier_1", 3200, 800),
        ("cross_piece", False, "verifier_2", 3200, 800),
        ("extract", True, "primary", 6000, 1500),
        ("repair", True, "primary", 6000, 1500),
        ("verify", True, "verifier_2", 3200, 800),
        ("reduce", True, "primary", 6000, 1500),
        ("reduce", True, "verifier_1", 3200, 800),
        ("reduce", True, "verifier_2", 3200, 800),
    ],
)
def test_stage_authorization(stage, stage2, role, authorized, reserve):
    budget = ModelBudget(
        window=64000, margin=100, output=16000, synthesis_output=6000, audit_output=3200
    )
    policy = stage_thinking_policy(
        ModelSpec(role, "route", budget, False, 65536), stage, stage2=stage2
    )
    assert (policy.authorized_output_tokens, policy.reasoning_reserve) == (authorized, reserve)


def test_provider_union_limits():
    union = {"anyOf": [{"type": "number"}, {"type": "string"}]}
    nullable = {"type": ["string", "null"]}
    schema = {
        "type": "object",
        "properties": {
            **{f"a{i}": union for i in range(8)},
            **{f"t{i}": nullable for i in range(8)},
        },
    }
    check_schema_complexity(schema, protocol="anthropic_messages")
    schema["properties"]["extra"] = nullable
    with pytest.raises(ValueError, match="union"):
        check_schema_complexity(schema, protocol="anthropic_messages")
    check_schema_complexity(schema, protocol="openai_chat")
    with pytest.raises(ValueError, match="union"):
        project_provider_schema(Stage1ExtractWireV3, protocol="anthropic_messages", max_unions=0)
    inline = project_provider_schema(
        Stage2ExtractWireV3, protocol="openai_chat", preserve_defs=False
    )
    assert "$defs" not in inline and "$ref" not in json.dumps(inline)


def test_thinking_rejection_restores_reasoning_reserve():
    budget = ModelBudget(window=64000, output=16000, margin=100)
    spec = ModelSpec(
        "primary",
        "route",
        budget,
        False,
        65536,
        supports_disable_thinking=True,
        structured_output_profile=replace(PROFILE, fallback_mode="prompt"),
    )
    initial_policy = stage_thinking_policy(spec, "extract")
    assert initial_policy.thinking_mode == "disabled"
    assert initial_policy.reasoning_effort is None
    assert initial_policy.reasoning_reserve == 0
    check_output_budget_split(14000, initial_policy.reasoning_reserve, 16000)

    initial_req, _ = prepare(
        "openai_chat",
        initial_policy.structured_output_profile,
        thinking_mode=initial_policy.thinking_mode,
        disable_thinking=initial_policy.thinking_mode == "disabled",
        reasoning_effort=initial_policy.reasoning_effort,
    )
    assert "thinking" in json.loads(initial_req.body_bytes)

    error = classify_protocol_error(422, "unsupported thinking")
    fallback_profile = initial_policy.structured_output_profile.after_rejection(
        error, request=initial_req
    )
    assert fallback_profile is not None and fallback_profile.rejected_parameter == "thinking"

    fallback_policy = stage_thinking_policy(spec, "extract", profile=fallback_profile)
    assert fallback_policy.thinking_mode is None
    assert fallback_policy.reasoning_effort is None
    assert fallback_policy.authorized_output_tokens == 16000
    assert fallback_policy.reasoning_reserve == 4000
    with pytest.raises(ValueError):
        check_output_budget_split(
            14000, fallback_policy.reasoning_reserve, fallback_policy.authorized_output_tokens
        )
    retry_req, _ = prepare(
        "openai_chat",
        fallback_policy.structured_output_profile,
        thinking_mode=fallback_policy.thinking_mode,
        reasoning_effort=fallback_policy.reasoning_effort,
    )
    retry_body = json.loads(retry_req.body_bytes)
    assert "thinking" not in retry_body and "reasoning_effort" not in retry_body


@pytest.mark.parametrize(
    "protocol,preferred,target,param",
    [
        ("openai_chat", "json_schema", "forced_tool", "response_format"),
        ("openai_chat", "json_object", "prompt", "response_format"),
        ("openai_responses", "json_schema", "prompt", "text.format"),
        ("openai_chat", "json_schema", "json_object", "json_schema"),
        ("anthropic_messages", "json_schema", "forced_tool", "output_config"),
        ("anthropic_messages", "json_schema", "prompt", "output_config.format"),
        ("openai_chat", "forced_tool", "json_object", "tools"),
        ("anthropic_messages", "forced_tool", "prompt", "tool_choice"),
        ("openai_chat", "json_schema", "prompt", "thinking"),
        ("anthropic_messages", "json_schema", "forced_tool", "thinking"),
        ("openai_chat", "json_schema", "prompt", "reasoning_effort"),
        ("openai_chat", "json_schema", "prompt", "max_completion_tokens"),
    ],
)
def test_fallback_omits_rejected_parameter(protocol, preferred, target, param):
    profile = replace(PROFILE, preferred_mode=preferred, fallback_mode=target)
    options = dict(
        reasoning_effort="low",
        use_max_completion_tokens=True,
        thinking_mode="disabled" if param == "thinking" else None,
        disable_thinking=param == "thinking",
    )
    initial, _ = prepare(protocol, profile, **options)
    error = classify_protocol_error(422, f"unsupported {param}")
    fallback = profile.after_rejection(error, request=initial)
    assert fallback is not None
    retry, decoder = prepare(protocol, fallback, **options)
    body = json.loads(retry.body_bytes)
    key = param.split(".")[0]
    original = json.loads(initial.body_bytes)
    if param == "json_schema":
        assert key in original["response_format"] and key not in body["response_format"]
    else:
        assert key in original and key not in body
    if param == "max_completion_tokens":
        assert body["max_tokens"] == 77
    if param in ("thinking", "reasoning_effort", "max_completion_tokens"):
        assert decoder.mode == preferred
    else:
        assert decoder.mode == target
    info = inspect_request(protocol, retry.body_bytes, include_prompt_mode=True)
    assert info["structured_output_mode"] == decoder.mode
    assert info["reasoning_effort"] == retry.reasoning_effort
    assert info["max_output_tokens"] == retry.max_output_tokens
    assert fallback.after_rejection(error, request=retry) is None


@pytest.mark.parametrize(
    "param",
    [
        "thinking",
        "reasoning_effort",
        "max_completion_tokens",
        "tools",
        "tool_choice",
        "text.format",
        "output_config",
        "output_config.format",
    ],
)
def test_no_retry_for_unsent_fields(param):
    profile = replace(PROFILE, fallback_mode="prompt")
    initial, _ = prepare("openai_chat", profile)
    assert (
        profile.after_rejection(
            classify_protocol_error(422, f"unsupported {param}"), request=initial
        )
        is None
    )


def test_rejected_format_cannot_use_json_object():
    error = classify_protocol_error(422, "unsupported response_format")
    assert PROFILE.after_rejection(error) is None
    assert PROFILE.after_rejection(error, request=prepare("openai_chat")[0]) is None


def test_stage1_full_authorization():
    spec = ModelSpec(
        "primary", "route", ModelBudget(window=64000, output=16000, margin=100), False, 65536
    )
    policy = stage_thinking_policy(spec, "extract")
    assert policy.reasoning_reserve == 4000
    with pytest.raises(ValueError):
        check_output_budget_split(14000, policy.reasoning_reserve, policy.authorized_output_tokens)


def test_explicit_provider_feature_rejection():
    message = (
        "Invalid parameter: 'response_format' of type 'json_schema' "
        "is not supported with this model."
    )
    error = dict(message=message, param="response_format", type="invalid_request_error")
    info = classify_protocol_error(400, json.dumps(dict(error=error)))
    assert info.downgrade_eligible and info.parameter == "response_format"


@pytest.mark.parametrize(
    "protocol,mode", [("openai_responses", "forced_tool"), ("anthropic_messages", "json_object")]
)
def test_incompatible_modes_fail_before_dispatch(protocol, mode):
    with pytest.raises(ValueError):
        prepare(protocol, replace(PROFILE, preferred_mode=mode, fallback_mode=None))


def test_stage_reasoning_and_budget_split():
    budget = ModelBudget(window=8000, margin=100, output=400, audit_output=200)
    spec = ModelSpec(
        "primary",
        "route",
        budget,
        False,
        65536,
        supports_disable_thinking=True,
        adaptive_thinking=True,
        structured_output_profile=PROFILE,
        use_max_completion_tokens=True,
    )
    for stage in ("extract", "repair", "inventory"):
        policy = stage_thinking_policy(spec, stage)
        assert policy.thinking_mode == "disabled" and policy.reasoning_effort is None
        assert policy.reasoning_reserve == 0
        req, _ = prepare("openai_chat", thinking_mode=policy.thinking_mode)
        assert json.loads(req.body_bytes)["thinking"] == {"type": "disabled"}
        low = stage_thinking_policy(replace(spec, supports_disable_thinking=False), stage)
        assert low.reasoning_effort == "low" and low.reasoning_reserve > 0
    for stage in ("audit", "cross_piece", "reduce"):
        policy = stage_thinking_policy(spec, stage)
        assert policy.thinking_mode == "adaptive" and policy.reasoning_effort == "medium"
        assert policy.reasoning_reserve == (100 if stage == "reduce" else 50)
        assert policy.structured_output_profile == PROFILE and policy.use_max_completion_tokens
        assert (
            stage_thinking_policy(replace(spec, disable_thinking=True), stage).reasoning_reserve
            == 0
        )
    check_output_budget_split(150, 50, 200)
    for args in [(151, 50, 200), (-1, 1, 100), (100, -1, 100), (True, 0, 1)]:
        with pytest.raises(ValueError):
            check_output_budget_split(*args)


def test_inspect_chat_completion_limit_and_reject_ambiguous_limits():
    body = dict(
        messages=[dict(role="user", content="u")],
        max_completion_tokens=77,
        response_format=dict(type="json_object"),
    )
    info = inspect_request("openai_chat", json.dumps(body).encode())
    assert info["max_output_tokens"] == 77
    assert info["structured_output_mode"] == "json_object"
    with pytest.raises(ValueError):
        inspect_request("openai_chat", json.dumps(dict(body, max_tokens=88)).encode())
