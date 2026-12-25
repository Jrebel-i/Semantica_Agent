import json
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, undefer
from test_stage1_semantic_v2 import BUDGET, MODELS, run, second, upload
from test_stage1_semantic_v2 import env as env

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.documents.models import ZoneAMigrationCall as Call
from semantica_agent.modules.operations.model_policy import resolve_model_policy

FALLBACK = "fallback-strong-model"


def enable(env, protocol="openai_chat", cap=1):
    client, settings, _ = env
    settings.llm_escalation_model = FALLBACK
    settings.llm_escalation_protocol = protocol
    settings.llm_escalation_reasoning_effort = "medium"
    if protocol == "anthropic_messages":
        settings.llm_escalation_auth_mode = "x_api_key"
        settings.llm_escalation_anthropic_version = "2023-06-01"
        settings.llm_escalation_thinking_mode = "adaptive"
    settings.llm_escalation_stage1_task_cap = cap
    settings.platform_model_budgets[FALLBACK] = BUDGET.model_copy(update=dict(output=4096))
    return resolve_model_policy(client.app.state.engine, settings)


def rows(env):
    with Session(env[0].app.state.engine) as db:
        return list(
            db.scalars(select(Call).options(undefer(Call.response_json)).order_by(Call.created_at))
        )


def fail_primary(env, stage="extract", code=None, fallback_invalid=False):
    gateway = env[2]
    original = gateway.call_semantic_stage
    if stage == "repair":
        gateway.mode = "repair"
    calls = []

    def primary(**kw):
        if kw["stage"].startswith(stage):
            calls.append(kw["model"])
            if code == "timeout":
                raise TimeoutError
            if code:
                raise DualModelCallError(
                    stage=stage,
                    code=code,
                    message="invalid",
                    capacity_reason="finish_length"
                    if code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                    else None,
                )
            return {}
        return original(**kw)

    def fallback(**kw):
        calls.append(kw["model"])
        assert kw["budget"].output == 4096 and not kw["audit"]
        return {} if fallback_invalid else original(**kw)

    gateway.call_semantic_stage = primary
    gateway.call_protocol_stage = fallback
    return calls


def test_policy_and_legacy_identity(env):
    client, settings, _ = env
    second(client)

    def resolve():
        return resolve_model_policy(client.app.state.engine, settings)

    def plan(policy, legacy=False):
        return migration.plan_digest_v3(
            policy,
            "v1",
            "0" * 64,
            "knowledge_only",
            [],
            repair_protocol="replacement-v1" if legacy else None,
        )

    original = resolve()
    assert enable(env, cap=0) == original
    active = enable(env)
    assert active.quorum == 2 and active.verifiers == original.verifiers
    assert plan(active, True) == plan(original, True)
    assert plan(active) != plan(original)
    settings.llm_escalation_reasoning_effort = "high"
    assert resolve().policy_digest != active.policy_digest
    for model in (*MODELS, "missing-budget"):
        settings.llm_escalation_model = model
        with pytest.raises(AppError) as err:
            resolve()
        assert err.value.status_code == 412
        assert err.value.code == (
            "MODEL_POLICY_INVALID" if model in MODELS else "MODEL_WINDOW_UNKNOWN"
        )


@pytest.mark.parametrize(
    "stage,protocol,code",
    [
        ("extract", "anthropic_messages", None),
        ("repair", "openai_chat", None),
        ("extract", "openai_chat", "MIGRATION_MODEL_INVALID_JSON"),
    ],
)
def test_stage1_dispatch(env, stage, protocol, code):
    second(env[0])
    policy = enable(env, protocol)
    calls = fail_primary(env, stage, code)
    task, _ = run(env, "# Source A\n# Source B")
    if stage == "repair":
        assert calls == [FALLBACK]
        assert task["stage"] == "staged_candidate", task
        records = rows(env)
        assert {r.model_name for r in records if r.stage.startswith("audit")} == set(MODELS[1:])
        (c,) = [r for r in records if r.stage.startswith(stage)]
        data = json.loads(c.response_json)
        assert data["parent_call_id"] == "direct_repair" and data["tier"] == "escalation"
        assert data["kind"] == "success" and c.model_name == FALLBACK
        assert data["accounting"]["output_reserved"] == 4096
        assert all(policy.key not in r.response_json for r in records)
        return
    assert calls == [MODELS[0], MODELS[0], FALLBACK]
    assert task["stage"] == "staged_candidate", task
    records = rows(env)
    assert {r.model_name for r in records if r.stage.startswith("audit")} == set(MODELS[1:])
    a, b, c = [r for r in records if r.stage.startswith(stage)]
    data = json.loads(c.response_json)
    assert json.loads(b.response_json)["kind"] == "escalation_pending"
    assert data["parent_call_id"] == b.call_id and data["tier"] == "escalation"
    assert data["kind"] == "success" and c.model_name == FALLBACK
    assert data["accounting"]["output_reserved"] == 4096
    assert c.request_sha256 != a.request_sha256
    assert all(policy.key not in r.response_json for r in records)
    if stage == "extract":
        payload = next(p for _, m, p in env[2].calls if m == FALLBACK)
        body = policy.escalation.prepare(
            migration._KNOWLEDGE_PROMPTS[stage],
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            4096,
        ).body_bytes
        assert sha256(body).hexdigest() == c.request_sha256


@pytest.mark.parametrize("stop", ["pending", "success", "tamper"])
def test_stage1_restart(env, monkeypatch, stop):
    enable(env)
    calls = fail_primary(env)
    client = env[0]
    url = upload(client, "Sales are recorded.") + "/run"
    send = Checkpoints._send

    def interrupt(self, *args, **kw):
        if (stop == "pending" and args[5] == FALLBACK) or (
            stop != "pending" and args[3].startswith("inventory")
        ):
            raise Superseded
        return send(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_send", interrupt)
        client.post(url)
    assert len(calls) == (2 if stop == "pending" else 3)
    if stop == "tamper":
        with Session(client.app.state.engine) as db, db.begin():
            row = db.scalar(select(Call).filter_by(model_name=FALLBACK))
            row.response_json = json.dumps(
                dict(json.loads(row.response_json), parent_call_id="tampered")
            )
    task = client.post(url).json()["data"]
    assert calls == [MODELS[0], MODELS[0], FALLBACK]
    if stop == "tamper":
        assert "CHECKPOINT_INCOMPLETE" in str(task)
    else:
        assert task["stage"] == "staged_candidate", task


@pytest.mark.parametrize(
    "stage,code",
    [
        ("inventory", None),
        ("audit", None),
        ("extract", "timeout"),
        ("extract", "MODEL_USAGE_OVERRUN"),
        ("extract", "MIGRATION_BUDGET_EXHAUSTED"),
        ("extract", "MIGRATION_MODEL_OUTPUT_LIMIT"),
        ("extract", "MODEL_RESULT_UNKNOWN"),
    ],
)
def test_stage1_boundaries(env, stage, code):
    enable(env)
    calls = fail_primary(env, stage, code)
    task, _ = run(env, "x")
    assert calls and FALLBACK not in calls
    assert task["stage"] != "staged_candidate"


@pytest.mark.parametrize("small_window", [False, True])
def test_stage1_cap_restart(env, monkeypatch, small_window):
    enable(env)
    if small_window:
        env[1].platform_model_budgets[FALLBACK] = BUDGET.model_copy(
            update=dict(window=4200, output=4096, margin=100)
        )
    calls = fail_primary(env, fallback_invalid=True)
    url = upload(env[0], "# A\n# B") + "/run"
    invoke = Checkpoints.invoke_call

    def stop(self, *args, **kw):
        if kw["node_call"].node.path == "L":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", stop)
        env[0].post(url)
    assert len(calls) == (2 if small_window else 3)
    task = env[0].post(url).json()["data"]
    assert "CHECKPOINT_INCOMPLETE" not in str(task) and len(calls) > 3
    assert calls.count(FALLBACK) == int(not small_window)


@pytest.mark.parametrize("legacy", [True, False])
def test_disabled_retry(env, monkeypatch, legacy):
    enable(env, cap=int(legacy))
    if legacy:
        monkeypatch.setitem(migration.EXECUTION_V3, "repair", "replacement-v1")
    calls = fail_primary(env)
    run(env, "x")
    assert calls == [MODELS[0]] * 2
    assert all("escalation" not in r.response_json for r in rows(env))


def test_stage1_policy_budget_and_stage2_invariance(env):
    from types import SimpleNamespace

    from semantica_agent.modules.operations.model_policy import read_policy_snapshot

    client, settings, _ = env
    second(client)
    with Session(client.app.state.engine) as db:
        base_s2_snap = read_policy_snapshot(db, settings, stage2=True).policy_digest
    base_s2_policy = resolve_model_policy(client.app.state.engine, settings, stage2=True)
    base_s1_policy = resolve_model_policy(client.app.state.engine, settings, stage2=False)

    enable(env, cap=1)
    with Session(client.app.state.engine) as db:
        after_s2_snap = read_policy_snapshot(db, settings, stage2=True).policy_digest
    after_s2_policy = resolve_model_policy(client.app.state.engine, settings, stage2=True)
    after_s1_policy = resolve_model_policy(client.app.state.engine, settings, stage2=False)
    assert after_s2_snap == base_s2_snap
    assert after_s2_policy.policy_digest == base_s2_policy.policy_digest
    assert after_s2_policy.escalation is None
    assert after_s1_policy.policy_digest != base_s1_policy.policy_digest

    settings.platform_model_budgets[FALLBACK] = BUDGET.model_copy(
        update=dict(window=10000, output=12000, margin=100)
    )
    with pytest.raises(AppError) as err:
        resolve_model_policy(client.app.state.engine, settings, stage2=False)
    assert (err.value.status_code, err.value.code) == (412, "MODEL_WINDOW_UNKNOWN")

    minimal_policy = SimpleNamespace(
        primary=base_s1_policy.primary,
        verifiers=base_s1_policy.verifiers,
        policy_digest=base_s1_policy.policy_digest,
        base_url=base_s1_policy.base_url,
    )
    assert migration.plan_digest_v3(minimal_policy, "v1", "0" * 64, "knowledge_only", [])


@pytest.mark.parametrize("stage", ["extract", "repair"])
def test_stage1_real_http_client_request_identity_and_repair_correction(env, monkeypatch, stage):
    from test_wave_d3_transport import _envelope, _FakeConnection

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, settings, gateway = env
    second(client)
    enable(env, protocol="openai_chat", cap=1)
    original = gateway.call_semantic_stage
    real_http = HttpPlatformDualModelClient(timeout_seconds=5)
    if stage == "repair":
        gateway.mode = "repair"
    captured = []

    def primary(**kw):
        if kw["stage"].startswith(stage):
            if stage == "repair":
                return dict(patches=[])
            return {}
        return original(**kw)

    def protocol_stage(**kw):
        reply_obj = original(
            stage=kw["stage"],
            payload=kw["payload"],
            model=kw["model"],
        )
        raw = _envelope("openai_chat", json.dumps(reply_obj, ensure_ascii=False))
        wire = {}
        captured.append(wire)
        return real_http.call_protocol_stage(
            connection_factory=lambda h, p, timeout: _FakeConnection(raw, captured=wire),
            **kw,
        )

    gateway.call_semantic_stage = primary
    gateway.call_protocol_stage = protocol_stage
    task, _ = run(env, "# Alpha rule\n# Beta rule")
    assert task["stage"] == "staged_candidate", task.get("error_code")
    assert len(captured) == 1
    wire = captured[0]
    raw_body = wire["raw_body"]
    assert wire["body"]["model"] == FALLBACK
    assert wire["body"]["reasoning_effort"] == "medium"
    assert "temperature" not in wire["body"]
    assert wire["body"]["max_tokens"] == 4096
    user_payload = json.loads(wire["body"]["messages"][-1]["content"])
    if stage == "repair":
        assert "targets" in user_payload
    rec = next(r for r in rows(env) if r.model_name == FALLBACK)
    saved = json.loads(rec.response_json)
    assert rec.request_sha256 == sha256(raw_body).hexdigest()
    assert saved["accounting"]["input_upper"] == len(raw_body)
    assert saved["accounting"]["output_reserved"] == 4096


def test_stage1_unsent_oversized_parent_releases_cap_for_child(env):
    client, settings, gateway = env
    second(client)
    policy = enable(env, protocol="openai_chat", cap=1)
    text_a = "# Section A\n" + ("alpha clause detail " * 90)
    text_b = "# Section B\n" + ("beta clause detail " * 90)
    doc = text_a + "\n" + text_b
    original = gateway.call_semantic_stage
    sizes = []

    def measure(**kw):
        if kw["stage"].startswith("extract"):
            sizes.append(
                len(
                    policy.escalation.prepare(
                        migration._KNOWLEDGE_PROMPTS["extract"],
                        json.dumps(kw["payload"], ensure_ascii=False, separators=(",", ":")),
                        4096,
                    ).body_bytes
                )
            )
            if len(sizes) == 1:
                raise DualModelCallError(
                    stage="extract",
                    code="MIGRATION_MODEL_OUTPUT_LIMIT",
                    capacity_reason="finish_length",
                    message="split",
                )
        return original(**kw)

    gateway.call_semantic_stage = measure
    run(env, doc)
    parent_bytes, child_bytes = sizes[0], max(sizes[1:])
    assert parent_bytes > child_bytes
    mid_bytes = (child_bytes + parent_bytes) // 2
    assert child_bytes < mid_bytes < parent_bytes
    settings.platform_model_budgets[FALLBACK] = BUDGET.model_copy(
        update=dict(window=4096 + 100 + mid_bytes, output=4096, margin=100)
    )

    calls = []

    def primary(**kw):
        if kw["stage"].startswith("extract"):
            calls.append((kw["model"], len(kw["payload"]["sources"])))
            if len(kw["payload"]["sources"]) == 2:
                return {}
            if kw["payload"]["sources"][0]["id"].endswith("_s1"):
                return {}
        return original(**kw)

    def fallback(**kw):
        calls.append((kw["model"], len(kw["payload"]["sources"])))
        return original(**kw)

    gateway.call_semantic_stage = primary
    gateway.call_protocol_stage = fallback
    task, _ = run(env, doc + "\n")
    assert task["stage"] == "staged_candidate", task
    assert calls.count((FALLBACK, 1)) == 1
    assert (FALLBACK, 2) not in calls
    latest_task_rows = [r for r in rows(env) if r.task_id == task["task_id"]]
    assert not any(
        json.loads(r.response_json)["kind"] == "escalation_pending"
        and json.loads(r.response_json)["path"] == ""
        for r in latest_task_rows
    )


def test_stage1_shared_json_retry_does_not_escalate_sibling_first_failure(env):
    client, _, gateway = env
    enable(env, cap=2)
    original = gateway.call_semantic_stage
    calls = []
    seen = {}

    def primary(**kw):
        if kw["stage"].startswith("extract"):
            path = kw["payload"]["execution"]["path"]
            calls.append((kw["model"], path))
            seen[path] = seen.get(path, 0) + 1
            if not path:
                raise DualModelCallError(
                    stage="extract",
                    code="MIGRATION_MODEL_OUTPUT_LIMIT",
                    capacity_reason="finish_length",
                    message="split",
                )
            if seen[path] == 1:
                raise DualModelCallError(
                    stage="extract",
                    code="MIGRATION_MODEL_INVALID_JSON",
                    message="bad json",
                )
        return original(**kw)

    def fallback(**kw):
        calls.append((kw["model"], kw["payload"]["execution"]["path"]))
        return original(**kw)

    gateway.call_semantic_stage = primary
    gateway.call_protocol_stage = fallback
    task, _ = run(env, "# Alpha\n# Beta")
    assert task["error_code"] == "MIGRATION_MODEL_INVALID_JSON"
    assert not any(m == FALLBACK for m, _ in calls)
    assert [p for _, p in calls] == ["", "L", "L", "R"]


def test_stage1_physical_leak_excluded_from_escalation(env):
    client, _, gateway = env
    enable(env, cap=1)
    original = gateway.call_semantic_stage
    calls = []

    def primary(**kw):
        if kw["stage"].startswith("extract"):
            calls.append(kw["model"])
            sid = kw["payload"]["sources"][0]["id"]
            return dict(
                sources=[
                    dict(
                        source_id=sid,
                        claims="malformed",
                        candidates=[dict(proposed_column="SecretPhysicalCol")],
                    )
                ]
            )
        return original(**kw)

    def fallback(**kw):
        calls.append(kw["model"])
        return original(**kw)

    gateway.call_semantic_stage = primary
    gateway.call_protocol_stage = fallback
    task, _ = run(env, "Alpha rule is recorded.")
    assert task["stage"] != "staged_candidate"
    assert calls == [MODELS[0], MODELS[0]]
    extract_rows = [r for r in rows(env) if r.stage.startswith("extract")]
    assert all(json.loads(r.response_json)["_blocked_sources"] for r in extract_rows)
    assert all("_redaction_tokens" in json.loads(r.response_json) for r in extract_rows)


def test_stage1_fallback_overrun_timeout_reconcile_and_sent_crash(env, monkeypatch):
    from test_wave_d3_transport import _envelope, _FakeConnection

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, _, gateway = env
    second(client)
    enable(env, protocol="openai_chat", cap=1)
    original = gateway.call_semantic_stage
    real_http = HttpPlatformDualModelClient(timeout_seconds=5)

    def invalid_extract(**kw):
        if kw["stage"].startswith("extract"):
            return {}
        return original(**kw)

    gateway.call_semantic_stage = invalid_extract

    def overrun_fallback(**kw):
        reply_obj = original(stage=kw["stage"], payload=kw["payload"], model=kw["model"])
        raw = _envelope(
            "openai_chat",
            json.dumps(reply_obj, ensure_ascii=False),
            usage={"prompt_tokens": 10, "completion_tokens": 4097},
        )
        return real_http.call_protocol_stage(
            connection_factory=lambda h, p, timeout: _FakeConnection(raw),
            **kw,
        )

    gateway.call_protocol_stage = overrun_fallback
    task_overrun, _ = run(env, "# Alpha\n# Beta")
    assert task_overrun["error_code"] == "MODEL_USAGE_OVERRUN"
    overrun_rows = [r for r in rows(env) if r.task_id == task_overrun["task_id"]]
    assert [r.model_name for r in overrun_rows] == [MODELS[0], MODELS[0], FALLBACK]

    mode = {"status": 504, "calls": 0}

    def timeout_then_ok(**kw):
        mode["calls"] += 1
        reply_obj = original(stage=kw["stage"], payload=kw["payload"], model=kw["model"])
        raw = _envelope("openai_chat", json.dumps(reply_obj, ensure_ascii=False))
        return real_http.call_protocol_stage(
            connection_factory=lambda h, p, timeout: _FakeConnection(raw, status=mode["status"]),
            **kw,
        )

    gateway.call_protocol_stage = timeout_then_ok
    url = upload(client, "Alpha rule is recorded.")
    failed = client.post(url + "/run").json()["data"]
    assert failed["error_code"] == "MODEL_RESULT_UNKNOWN"
    call_id = failed["outstanding_call_id"]
    assert call_id and mode["calls"] == 1
    with Session(client.app.state.engine) as db:
        row = db.get(Call, call_id)
        assert row.model_name == FALLBACK and row.state == "unknown"
    assert client.post(url + "/retry").status_code == 409
    assert client.post(url + "/retry", params=dict(reconciled_call_id=call_id)).status_code == 200
    mode["status"] = 200
    capped = client.post(url + "/run").json()["data"]
    assert capped["error_code"] == "MODEL_RESPONSE_INVALID"
    assert mode["calls"] == 1

    enable(env, protocol="openai_chat", cap=2)
    mode = {"status": 504, "calls": 0}
    url2 = upload(client, "Beta rule is recorded.")
    failed2 = client.post(url2 + "/run").json()["data"]
    assert failed2["error_code"] == "MODEL_RESULT_UNKNOWN"
    call_id2 = failed2["outstanding_call_id"]
    assert call_id2 and mode["calls"] == 1
    assert client.post(url2 + "/retry").status_code == 409
    assert client.post(url2 + "/retry", params=dict(reconciled_call_id=call_id2)).status_code == 200
    mode["status"] = 200
    recovered = client.post(url2 + "/run").json()["data"]
    assert recovered["stage"] == "staged_candidate", recovered
    assert mode["calls"] == 2

    crash_calls = []

    def crash_on_fallback(**kw):
        crash_calls.append(kw["model"])
        raise Superseded

    gateway.call_protocol_stage = crash_on_fallback
    crash_url = upload(client, "Gamma rule is recorded.")
    client.post(crash_url + "/run")
    assert crash_calls == [FALLBACK]
    with Session(client.app.state.engine) as db:
        sent_row = db.scalar(
            select(Call).filter_by(task_id=crash_url.rsplit("/", 1)[-1], model_name=FALLBACK)
        )
        assert sent_row is not None and sent_row.state == "sent"
    client.post(crash_url + "/run")
    assert crash_calls == [FALLBACK]


@pytest.mark.parametrize(
    "case_kind",
    [
        "input_overrun",
        "empty_choices_overrun",
        "duplicate_key_overrun",
        "refusal",
        "refusal_length",
        "refusal_oversized",
    ],
)
def test_stage1_primary_input_overrun_and_refusal_excluded_from_escalation(
    env, monkeypatch, case_kind
):
    from io import BytesIO
    from urllib import request as urllib_request

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client, _, gateway = env
    second(client)
    enable(env, protocol="openai_chat", cap=1)
    real_http = HttpPlatformDualModelClient(timeout_seconds=5)
    primary_calls = []
    fallback_calls = []
    oversized_refusal_raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "refusal": "refused",
                        "content": "x" * 160,
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }
    ).encode()

    class _FakeUrlResp(BytesIO):
        def __init__(self, body: bytes):
            super().__init__(body)
            self.headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    def fake_urlopen(req, timeout=None):
        primary_calls.append(len(req.data))
        if case_kind == "input_overrun":
            raw = json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "{}"},
                        }
                    ],
                    "usage": {"prompt_tokens": len(req.data) + 1, "completion_tokens": 2},
                }
            ).encode()
        elif case_kind == "empty_choices_overrun":
            raw = json.dumps(
                {
                    "choices": [],
                    "usage": {"input_tokens": len(req.data) + 1, "output_tokens": 2},
                }
            ).encode()
        elif case_kind == "duplicate_key_overrun":
            raw = (
                b'{"id":"1","id":"2","choices":[{"finish_reason":"stop",'
                b'"message":{"role":"assistant","content":"{}"}}],'
                b'"usage":{"prompt_tokens":5,"completion_tokens":999999}}'
            )
        elif case_kind == "refusal":
            raw = json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "refusal": "refused", "content": ""},
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode()
        elif case_kind == "refusal_length":
            raw = json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"role": "assistant", "refusal": "refused", "content": ""},
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode()
        else:
            raw = oversized_refusal_raw
        return _FakeUrlResp(raw)

    monkeypatch.setattr(urllib_request, "urlopen", fake_urlopen)
    if case_kind == "refusal_oversized":

        def call_small_wire(**kw):
            return real_http.call_semantic_stage(
                **{**kw, "wire_limit": len(oversized_refusal_raw) - 1}
            )

        gateway.call_semantic_stage = call_small_wire
    else:
        gateway.call_semantic_stage = real_http.call_semantic_stage

    def fallback_spy(**kw):
        fallback_calls.append(kw["model"])
        raise AssertionError("fallback must not be dispatched")

    gateway.call_protocol_stage = fallback_spy
    task, _ = run(env, "# Alpha rule\n# Beta rule")
    assert len(primary_calls) == 1
    assert fallback_calls == []
    assert task["error_code"] == (
        "MODEL_USAGE_OVERRUN"
        if case_kind in {"input_overrun", "empty_choices_overrun"}
        else "MIGRATION_MODEL_INVALID_RESPONSE"
    )
