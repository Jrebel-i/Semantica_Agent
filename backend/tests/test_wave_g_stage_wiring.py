import http.client
import json
import socket
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import upload
from test_stage2_adaptive_execution import Adaptive, analyze, scenario
from test_stage2_semantic_v2 import setup
from test_wave_d3_stage1 import enable as enable_stage1
from test_wave_d3_stage1 import fail_primary, rows
from test_wave_d3_stage2 import enable as enable_stage2
from test_wave_d3_stage2 import journal, spec
from test_wave_d3_transport import _envelope, _FakeConnection, _FakeResponse

from semantica_agent.core.structured_output import ProtocolErrorInfo, StructuredOutputProfile
from semantica_agent.modules.distillation import (
    investigation,
    semantic_batches,
    semantic_verify,
    synthesis,
    synthesis_records,
)
from semantica_agent.modules.documents import migrator, semantic_migration, usecases
from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
from semantica_agent.modules.operations.model_policy import ModelSpec
from semantica_agent.request_budget import BudgetError, ModelBudget

PROFILE = StructuredOutputProfile(
    preferred_mode="json_object",
    fallback_mode="prompt",
    schema_name="result",
    schema_version="v3",
    tool_name="submit",
)
WINDOW = ModelBudget(window=64000, output=16000, synthesis_output=16000, margin=100)
PARAMS = ["thinking", "response_format", "json_schema", "max_completion_tokens"]


def configured(model, param):
    return replace(
        model,
        structured_output_profile=replace(
            PROFILE, preferred_mode="json_schema" if param == "json_schema" else "json_object"
        ),
        supports_disable_thinking=True,
        use_max_completion_tokens=True,
    )


def all_stages(resolve):
    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(
            value,
            primary=configured(value.primary, "thinking"),
            verifiers=tuple(configured(m, "thinking") for m in value.verifiers),
        )

    return policy


def test_stage1_repair_downgrade_keeps_round(env, monkeypatch):
    client, _, gateway = env
    monkeypatch.setattr(usecases, "resolve_model_policy", all_stages(usecases.resolve_model_policy))
    gateway.mode = "repair"
    original = gateway.call_semantic_stage

    def dispatch(**kwargs):
        body = json.loads(kwargs["prepared"].body_bytes)
        stage = kwargs["stage"]
        if stage.startswith("repair") and "thinking" in body:
            raise reject("thinking")
        if stage.startswith("audit"):
            assert body["reasoning_effort"] == "medium"
        return original(**kwargs)

    gateway.call_semantic_stage = dispatch
    task = client.post(upload(client, "# one\n# two") + "/run").json()["data"]
    assert task["stage"] == "staged_candidate", task
    receipts = rows(env)
    parent, repair = [r for r in receipts if r.stage.startswith("repair")]
    assert parent.state == "failed"
    marker = json.loads(repair.response_json)
    assert marker["repair_round"] == 1 and marker["protocol_parent"] == parent.call_id


def test_stage2_verifier_downgrade(kb, monkeypatch):
    case = scenario(kb, 1, dual=False)
    monkeypatch.setattr(
        semantic_batches, "platform_policy", all_stages(semantic_batches.platform_policy)
    )

    class Gateway(Adaptive):
        def complete(self, *, request, **kwargs):
            body = json.loads(request)
            assert "max_completion_tokens" in body
            prompt = body["messages"][0]["content"]
            if "InventoryWireV3" in prompt and "thinking" in body:
                raise reject("thinking")
            if "AuditWireV3" in prompt:
                assert body["reasoning_effort"] == "medium"
            return super().complete(request=request, **kwargs)

    result = analyze(case, Gateway())
    assert result.phase == "merged"
    with Session(case[0]) as db:
        record = db.scalars(select(synthesis_records.BatchRecord).filter_by(stage="inv_1")).one()
        first, second = record.attempts
        assert record.state == "verified" and second["protocol_parent"] == first["request"]


def reject(param):
    return migrator.ProtocolRejectedError(ProtocolErrorInfo("unsupported_parameter", param))


def assert_downgrade(bodies, param):
    first, second = map(json.loads, bodies)
    assert first != second
    if param == "thinking":
        assert first.pop("thinking") == {"type": "disabled"} and "reasoning_effort" not in second
    elif param == "max_completion_tokens":
        first["max_tokens"] = first.pop(param)
    else:
        first.pop("response_format")
    assert first == second


@pytest.mark.parametrize("param", PARAMS)
def test_stage1_durable_downgrade(env, monkeypatch, param):
    client, _, gateway = env
    resolve = usecases.resolve_model_policy

    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(value, primary=configured(value.primary, param))

    monkeypatch.setattr(usecases, "resolve_model_policy", policy)
    original = gateway.call_semantic_stage
    bodies = []
    checked = []
    check = ModelBudget.check

    def observe(self, body):
        checked.append(body)
        return check(self, body)

    monkeypatch.setattr(ModelBudget, "check", observe)

    def dispatch(**kw):
        if kw["stage"].startswith("extract"):
            prepared = kw["prepared"]
            assert any(body is prepared.body_bytes for body in checked)
            bodies.append(prepared.body_bytes)
            receipt = rows(env)[-1]
            assert (
                receipt.request_sha256 == prepared.request_sha256
                and receipt.call_id == kw["call_id"]
            )
            assert json.loads(receipt.response_json)["accounting"]["input_upper"] == len(bodies[-1])
            if len(bodies) == 1:
                raise reject(param)
        return original(**kw)

    gateway.call_semantic_stage = dispatch
    url = upload(client, "one") + "/run"
    send = Checkpoints._send

    def interrupt(self, *args, **kwargs):
        if args[3].startswith("inventory"):
            raise Superseded
        return send(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_send", interrupt)
        client.post(url)
    assert_downgrade(bodies, param)
    parent, child = rows(env)
    assert parent.state == "failed" and child.state == "succeeded"
    assert child.call_id != parent.call_id and child.request_sha256 != parent.request_sha256
    assert json.loads(child.response_json)["protocol_parent"] == parent.call_id
    task = client.post(url).json()["data"]
    assert task["stage"] == "staged_candidate", task
    assert len(bodies) == 2


@pytest.mark.parametrize("block", ["budget", "second_rejection", "unsent_field"])
def test_stage1_stops_before_extra_dispatch(env, monkeypatch, block):
    client, _, gateway = env
    resolve = usecases.resolve_model_policy

    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(value, primary=configured(value.primary, "thinking"))

    monkeypatch.setattr(usecases, "resolve_model_policy", policy)
    if block == "budget":
        estimate = semantic_migration.estimate_stage

        def large(*args, **kwargs):
            return replace(estimate(*args, **kwargs), visible_tokens=7000)

        monkeypatch.setattr(semantic_migration, "estimate_stage", large)
    bodies = []

    def dispatch(**kw):
        bodies.append(kw["prepared"].body_bytes)
        raise reject(
            "tools"
            if block == "unsent_field"
            else "thinking"
            if len(bodies) == 1
            else "response_format"
        )

    gateway.call_semantic_stage = dispatch
    result = client.post(upload(client, "one") + "/run").json()["data"]
    assert result["stage"] != "staged_candidate"
    assert len(bodies) == (2 if block == "second_rejection" else 1)
    assert not any(r.error_code == "MIGRATION_MODEL_INVALID_JSON" for r in rows(env))


@pytest.mark.parametrize("param", [*PARAMS, "budget", "second_rejection", "unsent_field"])
def test_stage2_durable_downgrade(kb, monkeypatch, param):
    case = setup(kb)
    resolve = semantic_batches.platform_policy

    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(value, primary=configured(value.primary, param))

    monkeypatch.setattr(semantic_batches, "platform_policy", policy)
    checked = []
    bodies = []
    preflight = semantic_batches.Calls.preflight_request

    def observe(self, model, stage, request, **kwargs):
        checked.append(request)
        return preflight(self, model, stage, request, **kwargs)

    monkeypatch.setattr(semantic_batches.Calls, "preflight_request", observe)

    class Gateway:
        def complete(self, *, request, **kwargs):
            assert any(body is request for body in checked)
            with Session(case[0]) as db:
                record = db.scalars(select(synthesis_records.BatchRecord)).one()
                assert record.state == "sent"
                assert record.attempts[-1]["request_sha256"] == sha256(request).hexdigest()
            bodies.append(request)
            if param == "second_rejection":
                raise reject("thinking" if len(bodies) == 1 else "response_format")
            if len(bodies) == 1:
                raise reject({"budget": "thinking", "unsent_field": "tools"}.get(param, param))
            return synthesis.Answer(
                {"ok": True} if len(bodies) == 3 else {}, dict(prompt_tokens=4, completion_tokens=3)
            )

    gateway = Gateway()
    j = journal(case, gateway)
    node = spec(j)
    model = j.calls.models[0]
    body = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    node = replace(node, call=dict(node.call, request_bytes=body))
    if param not in PARAMS:
        if param == "budget":
            node = replace(
                node, call=dict(node.call, predicted_visible=model.window.output_reserve)
            )
        with pytest.raises(BudgetError if param == "budget" else synthesis.InvalidResponse):
            j.run_node(node)
        with pytest.raises(synthesis.InvalidResponse):
            journal(case, gateway).run_node(node)
        assert len(bodies) == (2 if param == "second_rejection" else 1)
        return
    if param == "response_format":
        settle = j._complete

        def interrupt(*args, **kwargs):
            settle(*args, **kwargs)
            raise RuntimeError("interrupted before readmission")

        monkeypatch.setattr(j, "_complete", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before readmission"):
            j.run_node(node)
        assert len(bodies) == 1
        j = journal(case, gateway)
    assert j.run_node(node).kind == "verified"
    assert journal(case, gateway).run_node(node).cached
    assert len(bodies) == 3 and bodies[0] is body and bodies[1] == bodies[2]
    assert_downgrade(bodies[:2], param)
    with Session(case[0]) as db:
        record = db.scalars(select(synthesis_records.BatchRecord)).one()
        a, b, c = record.attempts
        assert b["protocol_parent"] == a["request"] != b["request"]
        assert len({a["request_id"], b["request_id"], c["request_id"]}) == 3
        assert b["outcome"] == "retry_validation" and c["request"] != b["request"]
        assert "protocol_parent" not in c and c["request_sha256"] == b["request_sha256"]
        assert record.usage["batches"] == 1
        assert [v for _, v in synthesis_records._charged_attempts("extract", record.attempts)] == [
            True,
            False,
            False,
        ]


@pytest.mark.parametrize("case", ["ok", "multiple", "mixed", "name", "malformed"])
def test_tool_transports(monkeypatch, case):
    profile = replace(PROFILE, preferred_mode="forced_tool")
    prepared, decoder = migrator.prepare_semantic_request(
        model="route",
        budget=WINDOW,
        system_prompt="system",
        payload={},
        profile=profile,
        model_cls=semantic_verify.InventoryWireV3,
        use_max_completion_tokens=True,
    )
    function = dict(
        name="other" if case == "name" else "submit",
        arguments="[]" if case == "malformed" else '{"ok":true}',
    )
    msg = dict(
        content="extra" if case == "mixed" else None,
        tool_calls=[dict(type="function", function=function)] * (2 if case == "multiple" else 1),
    )
    raw = json.dumps(
        dict(
            choices=[dict(message=msg, finish_reason="tool_calls")],
            usage=dict(prompt_tokens=2, completion_tokens=3),
        )
    ).encode()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: _FakeResponse(raw))
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *a, **kw: _FakeConnection(raw))
    common = dict(base_url="https://example.test", api_key="key", model="route", decoder=decoder)

    def first():
        return migrator.HttpPlatformDualModelClient().call_semantic_stage(
            **common,
            stage="extract",
            call_id="id",
            budget=WINDOW,
            prepared=prepared,
            system_prompt="system",
            payload={},
        )

    def second():
        return investigation.HttpInvestigator(semantic=True).complete(
            **common, request=prepared.body_bytes, timeout=2
        )

    if case == "ok":
        assert first() == second() == {"ok": True}
    else:
        with pytest.raises(migrator.DualModelCallError) as exc:
            first()
        assert exc.value.code == "MIGRATION_MODEL_INVALID_JSON"
        with pytest.raises(synthesis.InvalidResponse):
            second()


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "unsupported_parameter"),
        (422, "unsupported_parameter"),
        (400, "invalid_schema"),
        (422, "quota_exceeded"),
        (401, ""),
        (403, ""),
        (429, ""),
        (500, ""),
    ],
)
def test_http_classification(monkeypatch, status, code):
    raw = json.dumps(
        dict(error=dict(code=code, param="response_format"), request_id="private")
    ).encode()
    captured = {}
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **kw: _FakeResponse(raw, status=status, captured=captured),
    )
    monkeypatch.setattr(
        "http.client.HTTPSConnection",
        lambda *a, **kw: _FakeConnection(raw, status=status, captured=captured),
    )
    common = dict(base_url="https://example.test", api_key="key", model="route")
    with pytest.raises(migrator.DualModelCallError) as first:
        migrator.HttpPlatformDualModelClient().call_semantic_stage(
            **common,
            stage="extract",
            call_id="id",
            budget=WINDOW,
            system_prompt="system",
            payload={},
        )
    with pytest.raises((ValueError, migrator.ProtocolRejectedError)) as second:
        client = investigation.HttpInvestigator(semantic=True)
        client.allow_protocol_downgrade = True
        client.complete(
            **common, request=synthesis.serialize(WINDOW, "route", "system", {}), timeout=2
        )
    for exc in (first, second):
        assert isinstance(exc.value, migrator.ProtocolRejectedError) == (
            code == "unsupported_parameter"
        )
        assert "private" not in repr(vars(exc.value))
    if status in (400, 422):
        assert captured["read_size"] == 8193


def test_split_and_stage_options():
    model = configured(ModelSpec("primary", "route", WINDOW, False, 65536), "thinking")
    for stage in ("extract", "inventory", "repair", "audit", "cross_piece_audit"):
        params, checksum, check = semantic_migration._request(model, stage, {"sources": []})
        check()
        body = params["prepared"].body_bytes
        assert sha256(body).hexdigest() == checksum
        if stage in ("audit", "cross_piece_audit"):
            assert json.loads(body)["reasoning_effort"] == "medium"
        else:
            assert json.loads(body)["thinking"] == {"type": "disabled"}
    for stage in ("audit", "verify", "reduce"):
        assert synthesis.stage_options(model, stage)["reasoning_effort"] == "medium"
    body = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    with pytest.raises(BudgetError):
        semantic_verify.fallback_request(model, "extract", body, reject("thinking").info, 12001)
    with pytest.raises(ValueError, match="union"):
        synthesis.serialize(
            WINDOW,
            "route",
            "system",
            {},
            protocol="anthropic_messages",
            anthropic_version="v1",
            model_cls=semantic_verify.Stage2ExtractWireV3,
            profile=replace(PROFILE, preferred_mode="json_schema"),
        )


@pytest.mark.parametrize("over_wire", [True, False])
def test_completion_usage(monkeypatch, over_wire):
    body = synthesis.serialize(WINDOW, "route", "system", {}, use_max_completion_tokens=True)
    raw = _envelope("openai_chat", "{}", usage=dict(prompt_tokens=1, completion_tokens=16001))
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *a, **kw: _FakeConnection(raw))
    client = investigation.HttpInvestigator(
        semantic=True, wire_limit=len(raw) - int(over_wire), split_capacity=True
    )
    with pytest.raises(synthesis.ResponseBudgetError):
        client.complete(
            base_url="https://example.test", api_key="key", model="route", request=body, timeout=2
        )


@pytest.mark.parametrize("tamper", [False, True])
def test_stage1_replay_validation_before_rejection(env, monkeypatch, tamper):
    client, _, gateway = env
    monkeypatch.setattr(usecases, "resolve_model_policy", all_stages(usecases.resolve_model_policy))
    original = gateway.call_semantic_stage
    sends = []

    def dispatch(**kw):
        if kw["stage"].startswith("extract"):
            sends.append(kw["prepared"].body_bytes)
            if len(sends) == 1:
                raise migrator.DualModelCallError(
                    stage="extract", code="MIGRATION_MODEL_INVALID_JSON", message="invalid"
                )
            if len(sends) == 2:
                raise reject("thinking")
        return original(**kw)

    gateway.call_semantic_stage = dispatch
    url = upload(client, "one") + "/run"
    send = Checkpoints._send

    def interrupt(self, *args, **kwargs):
        if args[3].startswith("inventory"):
            raise Superseded
        return send(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_send", interrupt)
        client.post(url)
    assert sends[0] == sends[1]
    assert_downgrade(sends[1:], "thinking")
    retry, rejection, child = rows(env)[:3]
    marker = json.loads(child.response_json)
    assert marker["protocol_parent"] == rejection.call_id
    assert marker["_prior_retries"][0][0] == retry.call_id
    if tamper:
        with Session(client.app.state.engine) as db, db.begin():
            saved = db.get(type(retry), retry.call_id)
            saved.request_sha256 = "f" * 64
            saved.response_json = json.dumps(
                dict(json.loads(saved.response_json), request_sha256=saved.request_sha256)
            )
    task = client.post(url).json()["data"]
    if tamper:
        assert task["error_code"] == "CHECKPOINT_INCOMPLETE", task
    else:
        assert task["stage"] == "staged_candidate", task
    assert len(sends) == 3


def test_stage1_rejected_repair_consumes_limit(env, monkeypatch):
    client, settings, gateway = env
    settings.stage1_max_repair_calls_per_piece = 1
    monkeypatch.setattr(usecases, "resolve_model_policy", all_stages(usecases.resolve_model_policy))
    gateway.mode = "repair"
    original = gateway.call_semantic_stage
    repairs = []

    def dispatch(**kw):
        if kw["stage"].startswith("repair"):
            repairs.append(kw["call_id"])
            if len(repairs) == 1:
                raise reject("thinking")
        return original(**kw)

    gateway.call_semantic_stage = dispatch
    client.post(upload(client, "# one\n# two") + "/run")
    assert len(repairs) == 1
    assert [r.call_id for r in rows(env) if r.stage.startswith("repair")] == repairs


def test_truncated_error_never_authorizes_downgrade():
    prefix = b'{"error":{"code":"unsupported_parameter","param":"thinking"}}'.ljust(8192)
    assert migrator.protocol_rejection(422, _FakeResponse(prefix))
    assert migrator.protocol_rejection(422, _FakeResponse(prefix + b"quota exceeded")) is None


def test_incomplete_framed_error_never_authorizes_downgrade():
    body = b'{"error":{"message":"unsupported thinking"}}'.ljust(61)
    reader, writer = socket.socketpair()
    with reader, writer, http.client.HTTPResponse(reader) as response:
        writer.sendall(b"HTTP/1.1 422 Invalid\r\nContent-Length: 10000\r\n\r\n" + body)
        writer.shutdown(socket.SHUT_WR)
        response.begin()
        assert migrator.protocol_rejection(response.status, response) is None
        assert response.length == 9939


@pytest.mark.parametrize("length", ["+61", "-1", "6_1", "６１", "60", "62", ""])
def test_invalid_error_framing(length):
    response = _FakeResponse(b'{"error":{"message":"unsupported thinking"}}'.ljust(61))
    response.headers["Content-Length"] = length
    assert migrator.protocol_rejection(400, response) is None


def test_legacy_investigation_settles_rejection(monkeypatch):
    raw = b'{"error":{"code":"unsupported_parameter","param":"thinking"}}'
    monkeypatch.setattr(
        "http.client.HTTPSConnection", lambda *a, **kw: _FakeConnection(raw, status=422)
    )
    tickets = Mock()
    config = investigation._Platform("https://example.test", "route", 1, "test-key", WINDOW, True)
    with pytest.raises(investigation._RequestRejected):
        investigation._ask(
            investigation.HttpInvestigator(),
            config,
            SimpleNamespace(rounds=0, left=lambda: 10),
            {},
            SimpleNamespace(model=lambda *args: nullcontext(10), _actual={}),
            tickets,
        )
    tickets.finish.assert_called_once_with(tickets.reserve.return_value, mode="settle")


@pytest.mark.parametrize(
    "mode,patch",
    [
        ("json_schema", {"response_format": {"type": "json_schema"}}),
        (
            "json_schema",
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"strict": 1, "name": "result", "schema": {"type": "object"}},
                }
            },
        ),
        ("forced_tool", {"tools": []}),
        (
            "forced_tool",
            {
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "other", "parameters": {"type": "object"}},
                    }
                ]
            },
        ),
        ("forced_tool", {"text": {"format": {}}}),
        ("prompt", {"tools": []}),
        ("prompt", {"output_config": {"format": None}}),
        ("json_object", {"tool_choice": "auto"}),
    ],
)
def test_malformed_structured_preflight(kb, mode, patch):
    calls = journal(setup(kb), None).calls
    profile = replace(PROFILE, preferred_mode=mode, fallback_mode=None)
    model = replace(calls.models[0], structured_output_profile=profile)
    valid = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    calls.preflight_request(model, "extract", valid)
    malformed = json.loads(valid)
    malformed.update(patch)
    with pytest.raises(BudgetError):
        calls.preflight_request(model, "extract", json.dumps(malformed).encode())


def configured_node(j):
    node = spec(j)
    body = semantic_verify.request(
        j.calls.models[0], "system", {}, semantic_verify.Stage2ExtractWireV3
    )
    return replace(node, call=dict(node.call, request_bytes=body))


def test_reconciled_downgrade_charges_new_version(kb, monkeypatch):
    case = setup(kb)
    engine, settings, run = case
    monkeypatch.setattr(
        semantic_batches, "platform_policy", all_stages(semantic_batches.platform_policy)
    )
    gateway = Mock()
    gateway.complete.side_effect = [
        reject("thinking"),
        TimeoutError(),
        synthesis.Answer({"ok": True}, dict(prompt_tokens=1, completion_tokens=2)),
    ]
    j = journal(case, gateway)
    node = configured_node(j)
    with pytest.raises(TimeoutError):
        j.run_node(node)
    with Session(engine) as db, db.begin():
        live = db.get(synthesis_records.Run, run.run_id)
        synthesis_records.reconcile(db, live, ack=True)
        live.version += 1
    with Session(engine) as db:
        resumed = engine, settings, db.get(synthesis_records.Run, run.run_id)
    assert journal(resumed, gateway).run_node(node).kind == "verified"
    assert journal(resumed, gateway).run_node(node).cached
    with Session(engine) as db:
        attempts = db.scalars(select(synthesis_records.BatchRecord)).one().attempts
        assert [a["count_map_batch"] for a in attempts] == [True, False, True]
        assert "protocol_parent" not in attempts[-1]


def test_reanalysis_ignores_parent_protocol_stop(kb, monkeypatch):
    case = setup(kb)
    engine, settings, run = case
    monkeypatch.setattr(
        semantic_batches, "platform_policy", all_stages(semantic_batches.platform_policy)
    )
    gateway = Mock()
    gateway.complete.side_effect = [
        reject("tools"),
        synthesis.Answer({"ok": True}, dict(prompt_tokens=1, completion_tokens=2)),
    ]
    j = journal(case, gateway)
    node = configured_node(j)
    with pytest.raises(synthesis.InvalidResponse):
        j.run_node(node)
    Run = synthesis_records.Run
    with Session(engine) as db, db.begin():
        parent = db.get(Run, run.run_id)
        fields = (
            "project_id",
            "task_id",
            "target",
            "proposal_id",
            "revision",
            "source",
            "user_id",
            "frozen",
            "config",
        )
        db.add(
            Run(
                run_id="child",
                previous_id=run.run_id,
                phase="running",
                version=1,
                usage={},
                **{k: getattr(parent, k) for k in fields},
            )
        )
    with Session(engine) as db:
        child = db.get(Run, "child")
    result = journal((engine, settings, child), gateway).run_node(node)
    assert result.kind == "verified" and not result.cached
    assert gateway.complete.call_count == 2


def test_thinking_fallback_rechecks_wire_capacity():
    model = configured(ModelSpec("primary", "route", WINDOW, False, 65536), "thinking")
    # 50,592 bytes with thinking disabled, 66,592 after restoring the reserve.
    group = [{"text": "x" * 10075, "mentions": []} for _ in range(2)]
    prediction = semantic_verify._check_prediction(model, "extract", group)
    body = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    with pytest.raises(BudgetError):
        semantic_verify.fallback_request(
            model, "extract", body, reject("thinking").info, prediction
        )


def with_escalation_profile(resolve, profile):
    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(
            value, escalation=replace(value.escalation, structured_output_profile=profile)
        )

    return policy


@pytest.mark.parametrize(
    "protocol,parameter,mode",
    [
        ("anthropic_messages", "output_config", "forced_tool"),
        ("anthropic_messages", "output_config.format", "prompt"),
        ("anthropic_messages", "thinking", "prompt"),
        ("openai_responses", "text.format", "prompt"),
        ("openai_chat", "response_format", "prompt"),
    ],
)
def test_stage1_native_escalation_downgrade(env, monkeypatch, protocol, parameter, mode):
    client, _, gateway = env
    enable_stage1(env, protocol, cap=2)
    profile = replace(PROFILE, preferred_mode="json_schema", fallback_mode=mode)
    monkeypatch.setattr(
        usecases,
        "resolve_model_policy",
        with_escalation_profile(usecases.resolve_model_policy, profile),
    )
    fail_primary(env)
    original = gateway.call_protocol_stage
    sends = []

    def native(**kw):
        assert kw["protocol"] == kw["prepared"].protocol == protocol
        sends.append(json.loads(kw["prepared"].body_bytes))
        if len(sends) == 1:
            raise reject(parameter)
        assert kw["decoder"].mode == ("json_schema" if parameter == "thinking" else mode)
        return original(**kw)

    gateway.call_protocol_stage = native
    task = client.post(upload(client, "one") + "/run").json()["data"]
    assert task["stage"] == "staged_candidate", task
    first, second = sends
    if parameter == "thinking":
        assert "thinking" in first and "thinking" not in second
    if parameter.startswith("output_config"):
        assert first["output_config"]["format"]["schema"] and "output_config" not in second
    if mode == "forced_tool":
        assert second["tools"][0]["name"] == second["tool_choice"]["name"] == "submit"


@pytest.mark.parametrize(
    "protocol,param", [("openai_responses", "text.format"), ("anthropic_messages", "thinking")]
)
def test_stage2_native_escalation_downgrade(kb, monkeypatch, protocol, param):
    case = setup(kb)
    settings = case[1]
    enable_stage2(settings, cap=2)
    settings.llm_escalation_protocol = protocol
    profile = PROFILE
    if protocol == "anthropic_messages":
        settings.llm_escalation_anthropic_version = "2023-06-01"
        settings.llm_escalation_thinking_mode = "adaptive"
        profile = replace(PROFILE, preferred_mode="prompt", fallback_mode="forced_tool")
    monkeypatch.setattr(
        semantic_batches,
        "platform_policy",
        with_escalation_profile(semantic_batches.platform_policy, profile),
    )
    gateway = Mock()
    gateway.complete.return_value = synthesis.Answer({}, dict(prompt_tokens=1, completion_tokens=1))
    gateway.complete_protocol.side_effect = [
        reject(param),
        synthesis.Answer({"ok": True}, dict(prompt_tokens=1, completion_tokens=2)),
    ]
    j = journal(case, gateway)
    node = spec(j)
    assert j.run_node(node).kind == "verified"
    assert journal(case, gateway).run_node(node).cached
    first, second = gateway.complete_protocol.call_args_list
    assert first.kwargs["protocol"] == second.kwargs["protocol"] == protocol
    field = param.split(".")[0]
    assert field in json.loads(first.kwargs["request"]) and field not in json.loads(
        second.kwargs["request"]
    )


def test_stage2_anthropic_inventory_forced_tool(kb, monkeypatch):
    case = setup(kb)
    resolve = semantic_batches.platform_policy

    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        model = replace(
            value.verifiers[0],
            protocol="anthropic_messages",
            anthropic_version="2023-06-01",
            structured_output_profile=replace(
                PROFILE, preferred_mode="json_schema", fallback_mode="forced_tool"
            ),
        )
        return replace(value, verifiers=(model, *value.verifiers[1:]))

    monkeypatch.setattr(semantic_batches, "platform_policy", policy)
    gateway = Mock()
    gateway.complete_protocol.side_effect = [
        reject("output_config.format"),
        synthesis.Answer({"ok": True}, dict(prompt_tokens=1, completion_tokens=1)),
    ]
    j = journal(case, gateway)
    node = spec(j, stage="inv_1", role="verifier_1")
    model = j.calls.models[1]
    packet = semantic_verify.request(
        model, "system", {}, semantic_verify.InventoryWireV3, stage="inventory"
    )
    node = replace(node, call=dict(node.call, request_bytes=packet))
    assert j.run_node(node).kind == "verified"
    assert journal(case, gateway).run_node(node).cached
    first, second = gateway.complete_protocol.call_args_list
    assert first.kwargs["protocol"] == second.kwargs["protocol"] == "anthropic_messages"
    assert second.kwargs["expected_tool_name"] == "submit"
    body = json.loads(second.kwargs["request"])
    assert "output_config" not in body and body["tools"][0]["input_schema"]
    body["tools"][0]["input_schema"] = {}
    with pytest.raises(BudgetError):
        j.calls.preflight_request(
            replace(
                model,
                structured_output_profile=replace(
                    model.structured_output_profile,
                    preferred_mode="forced_tool",
                    fallback_mode=None,
                    rejected_parameter="output_config.format",
                ),
            ),
            "inv_1",
            json.dumps(body).encode(),
        )


def test_stage1_escalation_rejection_consumes_cap(env, monkeypatch):
    client, _, gateway = env
    enable_stage1(env, "openai_responses", cap=1)
    monkeypatch.setattr(
        usecases,
        "resolve_model_policy",
        with_escalation_profile(usecases.resolve_model_policy, PROFILE),
    )
    fail_primary(env)
    gateway.call_protocol_stage = Mock(side_effect=reject("text.format"))
    task = client.post(upload(client, "one") + "/run").json()["data"]
    assert gateway.call_protocol_stage.call_count == 1
    assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED"


def test_native_primary_stage1_replays_downgrade(env, monkeypatch):
    client, _, gateway = env
    resolve = usecases.resolve_model_policy

    def policy(*args, **kwargs):
        value = resolve(*args, **kwargs)
        return replace(
            value,
            primary=replace(
                value.primary,
                protocol="anthropic_messages",
                anthropic_version="2023-06-01",
                auth_mode="x_api_key",
                structured_output_profile=replace(
                    PROFILE, preferred_mode="json_schema", fallback_mode="forced_tool"
                ),
            ),
        )

    monkeypatch.setattr(usecases, "resolve_model_policy", policy)
    sends = []

    def native(**kw):
        assert kw["prepared"].protocol == "anthropic_messages"
        assert kw["prepared"].auth_mode == "x_api_key"
        sends.append(kw["decoder"].mode)
        if len(sends) == 1:
            raise reject("output_config.format")
        return gateway.call_semantic_stage(**kw)

    gateway.call_protocol_stage = native
    task = client.post(upload(client, "one") + "/run").json()["data"]
    assert task["stage"] == "staged_candidate", task
    assert sends == ["json_schema", "forced_tool"]


def test_responses_preflight_checks_schema_strictness(kb):
    calls = journal(setup(kb), None).calls
    model = replace(
        calls.models[0],
        protocol="openai_responses",
        supports_disable_thinking=True,
        structured_output_profile=replace(PROFILE, preferred_mode="json_schema"),
    )
    body = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    calls.preflight_request(model, "extract", body)
    malformed = json.loads(body)
    assert synthesis.stage_thinking_policy(model, "extract", stage2=True).reasoning_reserve > 0
    malformed["text"]["format"]["strict"] = False
    with pytest.raises(BudgetError):
        calls.preflight_request(model, "extract", json.dumps(malformed).encode())


@pytest.mark.parametrize(
    "protocol,mode,mutation",
    [
        ("openai_chat", "forced_tool", "strict"),
        ("openai_chat", "forced_tool", "parallel"),
        ("openai_chat", "forced_tool", "string"),
        ("openai_chat", "forced_tool", "object"),
        ("anthropic_messages", "forced_tool", "string"),
        ("anthropic_messages", "forced_tool", "object"),
        ("openai_chat", "json_schema", "object"),
        ("openai_responses", "json_schema", "object"),
        ("anthropic_messages", "json_schema", "object"),
    ],
)
def test_stage_schema_integrity(kb, protocol, mode, mutation):
    calls = journal(setup(kb), None).calls
    model = replace(
        calls.models[1],
        protocol=protocol,
        anthropic_version="2023-06-01",
        structured_output_profile=replace(PROFILE, preferred_mode=mode, fallback_mode=None),
    )
    packet = semantic_verify.request(
        model, "system", {}, semantic_verify.InventoryWireV3, stage="inventory"
    )
    calls.preflight_request(model, "inv_1", packet)
    body = json.loads(packet)
    if mutation == "strict":
        body["tools"][0]["function"]["strict"] = False
    elif mutation == "parallel":
        body["parallel_tool_calls"] = True
    else:
        replacement = {"type": mutation}
        if mode == "forced_tool":
            tool = body["tools"][0]
            if protocol == "openai_chat":
                tool["function"]["parameters"] = replacement
            else:
                tool["input_schema"] = replacement
        elif protocol == "openai_chat":
            body["response_format"]["json_schema"]["schema"] = replacement
        else:
            body["text" if protocol == "openai_responses" else "output_config"]["format"][
                "schema"
            ] = replacement
    malformed = json.dumps(body).encode()
    with pytest.raises(BudgetError):
        calls.preflight_request(model, "inv_1", malformed)
    if mutation != "object":
        with pytest.raises(ValueError):
            semantic_batches.llm_protocol.inspect_request(protocol, malformed)


@pytest.mark.parametrize("protocol", ["anthropic_messages", "openai_responses"])
def test_native_protocol_alone_selects_both_transports(kb, protocol):
    calls = journal(setup(kb), None).calls
    spec = ModelSpec("primary", "route", WINDOW, False, 65536, protocol=protocol)
    params, _, check = semantic_migration._request(spec, "extract", {"sources": []})
    check()
    prepared = params["prepared"]
    assert prepared.protocol == protocol
    model = replace(
        calls.models[0],
        protocol=protocol,
        anthropic_version=spec.anthropic_version,
        window=WINDOW,
        disable_thinking=False,
    )
    packet = semantic_verify.request(model, "system", {}, semantic_verify.Stage2ExtractWireV3)
    calls.preflight_request(model, "extract", packet)
    for raw in (prepared.body_bytes, packet):
        body = json.loads(raw)
        assert "response_format" not in body
        if protocol == "anthropic_messages":
            assert prepared.extra_headers["anthropic-version"]
            assert body["system"] and body["messages"][0]["role"] == "user"
        else:
            assert body["instructions"] and body["input"] and "messages" not in body


@pytest.mark.parametrize("mode", ["json_schema", "forced_tool"])
@pytest.mark.parametrize("valid", [True, False])
def test_incompatible_escalation_preserves_primary(kb, monkeypatch, mode, valid):
    case = setup(kb)
    settings = case[1]
    enable_stage2(settings, cap=2)
    settings.llm_escalation_protocol = "anthropic_messages"
    settings.llm_escalation_anthropic_version = "2023-06-01"
    monkeypatch.setattr(
        semantic_batches,
        "platform_policy",
        with_escalation_profile(
            semantic_batches.platform_policy, replace(PROFILE, preferred_mode=mode)
        ),
    )
    gateway = Mock()
    gateway.complete.return_value = synthesis.Answer(
        {"ok": True} if valid else {}, dict(prompt_tokens=1, completion_tokens=1)
    )
    j = journal(case, gateway)
    node = spec(j)
    esc_type = type(j.calls.policy.escalation)
    prepare = esc_type.prepare_semantic

    def prepare_after_primary(self, *args, **kwargs):
        assert gateway.complete.call_count == 2
        return prepare(self, *args, **kwargs)

    monkeypatch.setattr(esc_type, "prepare_semantic", prepare_after_primary)
    outcome = j.run_node(node)
    if valid:
        assert outcome.kind == "verified"
        assert journal(case, gateway).run_node(node).cached
    else:
        assert outcome.kind == "terminal_invalid"
    assert gateway.complete.call_count == (1 if valid else 2)
    gateway.complete_protocol.assert_not_called()


@pytest.mark.parametrize("source_bytes", [22000, 30000])
def test_configured_singleton_initial_admission_and_thinking_revalidation(source_bytes):
    model = configured(ModelSpec("primary", "route", WINDOW, False, 65536), "thinking")
    group = [{"text": "x" * source_bytes, "mentions": []}]
    prediction = semantic_verify._check_prediction(model, "extract", group)
    packet = semantic_verify.request(
        model, "system", {"sources": group}, semantic_verify.Stage2ExtractWireV3
    )
    assert len(packet) < 64000
    with pytest.raises(BudgetError):
        semantic_verify.fallback_request(
            model, "extract", packet, reject("thinking").info, prediction
        )


def test_duplicate_or_conflicting_content_length_headers_reject_downgrade():
    from email.message import Message

    body = b'{"error":{"message":"unsupported thinking"}}'

    class FakeResp:
        def __init__(self, headers):
            self.headers = headers
            self.length = 0

        def read(self, _n=-1):
            return body

    msg = Message()
    msg.add_header("Content-Length", str(len(body)))
    msg.add_header("Content-Length", "10000")
    assert migrator.protocol_rejection(422, FakeResp(msg)) is None

    msg_same = Message()
    msg_same.add_header("Content-Length", str(len(body)))
    msg_same.add_header("Content-Length", str(len(body)))
    assert migrator.protocol_rejection(422, FakeResp(msg_same)) is None

    msg_csv = Message()
    msg_csv.add_header("Content-Length", f"{len(body)}, 10000")
    assert migrator.protocol_rejection(422, FakeResp(msg_csv)) is None

    msg_csv_same = Message()
    msg_csv_same.add_header("Content-Length", f"{len(body)}, {len(body)}")
    assert migrator.protocol_rejection(422, FakeResp(msg_csv_same)) is None


def test_schema_numeric_zero_and_stage1_tampered_forced_tool_rejected(kb, monkeypatch):
    from semantica_agent.core.structured_output import prepare_structured_request
    from semantica_agent.modules.documents.semantic_wire import Stage1ExtractWireV3

    case = setup(kb)
    model = configured(ModelSpec("primary", "route", WINDOW, False, 65536), "json_schema")
    orig_policy = semantic_batches.platform_policy
    monkeypatch.setattr(
        semantic_batches,
        "platform_policy",
        lambda *a, **kw: replace(orig_policy(*a, **kw), primary=model),
    )
    calls = journal(case, Mock()).calls
    valid_bytes = semantic_verify.request(
        model, "system", {"sources": []}, semantic_verify.Stage2ExtractWireV3
    )
    tampered = json.loads(valid_bytes)
    tampered["response_format"]["json_schema"]["schema"]["additionalProperties"] = 0
    with pytest.raises(BudgetError):
        calls.preflight_request(model, "extract", json.dumps(tampered).encode())

    profile = StructuredOutputProfile(
        preferred_mode="forced_tool",
        fallback_mode="prompt",
        schema_name="stage1_extract",
        schema_version="v3",
        tool_name="submit_stage1",
    )
    prepared, decoder = prepare_structured_request(
        protocol="openai_chat",
        model="route",
        system_prompt="s",
        user_content="u",
        max_output_tokens=100,
        profile=profile,
        model_cls=Stage1ExtractWireV3,
    )
    body = json.loads(prepared.body_bytes)
    body["tools"][0]["function"]["parameters"] = {"type": "object"}
    bad_prepared = replace(prepared, body_bytes=json.dumps(body).encode())
    with pytest.raises(ValueError, match="schema"):
        migrator._inspect_prepared(bad_prepared, decoder, "openai_chat", "route", 100)

    body_zero = json.loads(prepared.body_bytes)
    body_zero["tools"][0]["function"]["parameters"]["additionalProperties"] = 0
    bad_zero = replace(prepared, body_bytes=json.dumps(body_zero).encode())
    with pytest.raises(ValueError, match="schema"):
        migrator._inspect_prepared(bad_zero, decoder, "openai_chat", "route", 100)

    body_valid_other = json.loads(prepared.body_bytes)
    body_valid_other["tools"][0]["function"]["parameters"] = {
        "type": "object",
        "properties": {"other": {"type": "string"}},
        "required": ["other"],
        "additionalProperties": False,
    }
    bad_digest = replace(prepared, body_bytes=json.dumps(body_valid_other).encode())
    with pytest.raises(ValueError, match="digest"):
        migrator._inspect_prepared(bad_digest, decoder, "openai_chat", "route", 100)
