import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_stage2_adaptive_execution import Adaptive, analyze, private_case, scenario
from test_stage2_semantic_v2 import setup
from test_synthesis_checkpoints import dispatch
from test_synthesis_control import command, post

from semantica_agent.core.llm_protocol import inspect_request
from semantica_agent.modules.distillation import (
    budget_ledger,
    semantic_batches,
    synthesis,
    synthesis_worker,
)
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.semantic_audit import planning

FALLBACK = "fallback-strong-model"


def enable(settings, cap=1):
    settings.llm_escalation_model = FALLBACK
    settings.llm_escalation_protocol = "openai_responses"
    settings.llm_escalation_reasoning_effort = "medium"
    settings.llm_escalation_stage2_run_cap = cap
    settings.platform_model_budgets[FALLBACK] = next(
        iter(settings.platform_model_budgets.values())
    ).model_copy(update=dict(window=64000, output=9000, synthesis_output=3500))


class Gateway:
    def __init__(self, result=None):
        self.primary = []
        self.fallback = []
        self.result = {"ok": True} if result is None else result

    def complete(self, *, request, **kwargs):
        self.primary.append(request)
        return synthesis.Answer({}, dict(prompt_tokens=10, completion_tokens=4))

    def complete_protocol(self, *, request, model, protocol, **kwargs):
        self.fallback.append(request)
        assert model == FALLBACK and protocol == "openai_responses"
        return synthesis.Answer(self.result, dict(prompt_tokens=20, completion_tokens=7))


def spec(journal, stage="extract", role="primary", count=1, root="root"):
    model = journal.calls.models[0 if role == "primary" else 1]
    keys = [f"{root}-{n}" for n in range(count)]
    packet = synthesis.serialize(
        model.window, model.model, stage, dict(inputs=keys), disable_thinking=model.disable_thinking
    )

    def validate(answer):
        if answer != {"ok": True}:
            raise ValueError

    node = planning.RequestNode(
        stage,
        role,
        root,
        "",
        int(stage == "repair"),
        tuple(planning.SourceInterval(k, i, i) for i, k in enumerate(keys, 1)),
        sha256(packet).hexdigest(),
        0,
    )
    call = dict(
        stage=stage,
        request_bytes=packet,
        inputs=keys,
        role=role,
        model_spec=model,
        repair_round=node.repair_round,
        count_map_batch=stage == "extract",
        validate=validate,
    )
    return records.NodeCallSpec(call, node, records.digest(journal.config))


def journal(case, client):
    return records.Journal(semantic_batches.Calls(*case, client), None)


@pytest.mark.parametrize("stage", ["extract", "repair"])
def test_stage2_dispatch(kb, stage):
    case = setup(kb)
    engine, settings, run = case
    enable(settings)
    client = Gateway()
    j = journal(case, client)
    node = spec(j, stage)
    outcome = j.run_node(node)
    assert outcome.kind == "verified" and not outcome.cached
    assert journal(case, client).run_node(node).cached
    info = inspect_request("openai_responses", client.fallback[0])
    assert info["max_output_tokens"] == 3500 and info["reasoning_effort"] == "medium"
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        if stage == "repair":
            assert len(client.primary) == 0 and len(client.fallback) == 1
            (c,) = row.attempts
            assert c["tier"] == "escalation" and c["parent_request"] == "direct_repair"
            assert c["escalation_request_sha256"] == sha256(client.fallback[0]).hexdigest()
            assert c["escalation_fingerprint"] == db.get(Run, run.run_id).config["escalation"]
            assert j.calls.policy.key not in json.dumps([j.config, row.attempts])
            assert row.usage["batches"] == 0 and row.usage["requests"] == 1
            assert row.usage["output_tokens"] == 7 and row.usage["input_tokens"] == 20
        else:
            assert len(client.primary) == 2 and len(client.fallback) == 1
            assert (
                info["user_content"]
                == inspect_request("openai_chat", client.primary[0])["user_content"]
            )
            a, b, c = row.attempts
            assert a["outcome"] == "retry_validation" and b["outcome"] == "escalate_validation"
            assert c["tier"] == "escalation" and c["parent_request"] == b["request"]
            assert c["escalation_request_sha256"] == sha256(client.fallback[0]).hexdigest()
            assert c["escalation_fingerprint"] == db.get(Run, run.run_id).config["escalation"]
            assert j.calls.policy.key not in json.dumps([j.config, row.attempts])
            assert row.usage["batches"] == 1 and row.usage["requests"] == 3
            assert row.usage["output_tokens"] == 15 and row.usage["input_tokens"] == 40
        charge = db.scalar(
            select(budget_ledger._Reservation).filter_by(request_id=row.request_ids[0] + "/model/1")
        )
        assert charge.reserved["output_tokens"] == 3500 and charge.reserved["batches"] == 0
        assert charge.actual["output_tokens"] == 7


def test_stage2_disabled(kb):
    case = setup(kb)
    gateway = Gateway()
    before = journal(case, gateway)
    enable(case[1], cap=0)
    after = journal(case, gateway)
    assert before.config == after.config and "escalation" not in after.config
    node = spec(before)
    assert before.run_node(node).kind == "terminal_invalid"
    assert after.run_node(node).cached
    assert gateway.primary == [node.call["request_bytes"]] * 2 and not gateway.fallback


@pytest.mark.parametrize(
    "stage,role", [("inv_1", "verifier_1"), ("audit_2", "verifier_2"), ("extract", "verifier_1")]
)
def test_no_verifier_substitution(kb, stage, role):
    case = setup(kb)
    enable(case[1])
    gateway = Gateway()
    j = journal(case, gateway)
    assert j.run_node(spec(j, stage, role)).kind == "terminal_invalid"
    assert len(gateway.primary) == 2 and not gateway.fallback


@pytest.mark.parametrize("count", [1, 2])
def test_cap_restart(kb, count):
    case = setup(kb)
    enable(case[1])
    gateway = Gateway({})
    j = journal(case, gateway)
    node = spec(j, count=count)
    assert j.run_node(node).kind == ("split" if count == 2 else "terminal_invalid")
    assert len(gateway.fallback) == 1
    restarted = journal(case, gateway)
    assert restarted.run_node(node).cached
    assert restarted.run_node(spec(restarted, root="other")).kind == "terminal_invalid"
    assert len(gateway.fallback) == 1 and len(gateway.primary) == 4


def test_pending_restart_and_unsent(kb, monkeypatch):
    case = setup(kb)
    enable(case[1])
    gateway = Gateway()
    j = journal(case, gateway)
    node = spec(j)
    invoke = j.calls.invoke_request

    def reject(*args, **kw):
        if kw.get("escalation"):
            raise synthesis.PreDispatchError("blocked")
        return invoke(*args, **kw)

    monkeypatch.setattr(j.calls, "invoke_request", reject)
    with pytest.raises(synthesis.PreDispatchError):
        j.run_node(node)
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "rejected" and row.attempts[-1]["outcome"] == "escalate_validation"
        assert not row.request_ids
    assert not gateway.fallback


def test_concurrent_cap(kb):
    case = setup(kb)
    enable(case[1])
    gateway = Gateway()
    j = journal(case, gateway)
    barrier = Barrier(2, timeout=30)

    def execute(root):
        node = spec(j, root=root)

        def invalid(answer):
            barrier.wait()
            raise ValueError

        node.call["validate"] = lambda answer: None if answer else invalid(answer)
        return j.run_node(node).kind

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(execute, ["a", "b"])) == ["terminal_invalid", "verified"]
    assert len(gateway.fallback) == 1


@pytest.mark.parametrize(
    "content,expected",
    [(' {"ok":true} ', "verified"), ('```json\n{"ok":true}\n```', "terminal_invalid")],
)
def test_protocol_transport_uses_strict_json(kb, monkeypatch, content, expected):
    from test_wave_d3_transport import _envelope, _FakeConnection

    case = setup(kb)
    enable(case[1])
    captures = []

    def connect(*args, **kwargs):
        capture = {}
        captures.append(capture)
        raw = (
            _envelope("openai_chat", "invalid")
            if len(captures) <= 2
            else _envelope("openai_responses", content)
        )
        return _FakeConnection(raw, captured=capture)

    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    j = journal(case, None)
    node = spec(j)
    assert j.run_node(node).kind == expected
    assert journal(case, None).run_node(node).cached
    assert len(captures) == 3 and captures[-1]["path"].endswith("/responses")
    assert captures[-1]["body"]["model"] == FALLBACK
    assert j.calls.usage["output_tokens"] == 9


@pytest.mark.parametrize(
    "error", [TimeoutError, synthesis.ResponseBudgetError, synthesis.PreDispatchError]
)
def test_stage2_hard_stops(kb, error):
    case = setup(kb)
    enable(case[1])

    class Stop(Gateway):
        def complete(self, **kwargs):
            raise error("blocked")

    gateway = Stop()
    j = journal(case, gateway)
    with pytest.raises(error):
        j.run_node(spec(j))
    assert not gateway.fallback


def test_capacity(kb):
    case = setup(kb)
    enable(case[1])

    class Capacity(Gateway):
        def complete(self, **kw):
            raise synthesis.OutputCapacityError("finish_length")

    gateway = Capacity()
    j = journal(case, gateway)
    assert j.run_node(spec(j, count=2)).kind == "split"
    assert not gateway.fallback


def test_rejected_fallback_purges_leak(kb):
    case = private_case(kb)
    enable(case[1])

    class Leak(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract" and len(keys) == 1:
                if keys == self.requests[0][1][:1]:
                    answer["claims"][0]["rule"]["assertion"] += " PrivateColumn"
                    return answer
                return {}
            return super().result(stage, keys, answer)

        def complete_protocol(self, **kwargs):
            return dict(physical_evidence=[dict(dimensions=["PrivateColumn"])])

    gateway = Leak()
    assert analyze(case, gateway).phase == "blocked"
    with Session(case[0]) as db:
        earlier = db.get(Evidence, (case[2].run_id, gateway.requests[0][1][0]))
        assert earlier.status == "MERGED"
        assert any(
            a.get("restricted_identifiers") == ["PrivateColumn"] and a.get("tier") == "escalation"
            for attempts in db.scalars(select(records.BatchRecord.attempts))
            for a in attempts
        )


def test_pause_restart(kb):
    case = scenario(kb, 1)
    engine, settings, run = case
    enable(settings)
    job = dispatch(kb[0], run, "start")

    class Pause(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                self.answer = answer
                if len(self.requests) == 2:
                    response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                    assert response.json()["data"]["phase"] == "pausing"
                return {}
            return answer

        def complete_protocol(self, **kwargs):
            return self.answer

    gateway = Pause()
    with pytest.raises(synthesis_worker.Paused):
        analyze(case, gateway, job=job)
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert row.attempts[-1]["outcome"] == "escalate_validation"
        paused = db.get(Run, run.run_id)
    done = analyze(case, gateway, job=dispatch(kb[0], paused, "resume"))
    assert done.phase == "merged" and gateway.sizes("extract") == [1, 1]
    assert done.usage["batches"] == 1
    with Session(engine) as db:
        saved = db.scalar(select(records.BatchRecord).filter_by(stage="extract"))
        assert saved.attempts[-1]["tier"] == "escalation"
        assert saved.attempts[-1]["version"] != saved.attempts[-2]["version"]


def test_stage2_policy_rejection_excluded_from_escalation(kb, monkeypatch):
    from test_wave_d3_transport import _FakeConnection

    case = setup(kb)
    enable(case[1], cap=1)
    captures = []
    filtered_raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "content_filter",
                    "message": {
                        "role": "assistant",
                        "content": '{"physical_evidence":[{"dimensions":["RestrictedCol"]}]}',
                    },
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3},
        }
    ).encode()

    def connect(*args, **kwargs):
        cap = {}
        captures.append(cap)
        return _FakeConnection(filtered_raw, captured=cap)

    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    j = journal(case, None)
    node = spec(j)
    node = records.NodeCallSpec(
        node.call,
        node.node,
        node.plan_digest,
        harvest=lambda ans: (
            set(
                d
                for item in (ans.get("physical_evidence") or [])
                for d in item.get("dimensions", [])
            )
            if isinstance(ans, dict)
            else set()
        ),
    )
    outcome = j.run_node(node)
    assert outcome.kind == "terminal_invalid"
    assert len(captures) == 2
    assert all(c["path"].endswith("/chat/completions") for c in captures)
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert len(row.attempts) == 2
        assert all(a.get("tier") is None for a in row.attempts)
        assert row.attempts[0]["restricted_identifiers"] == ["RestrictedCol"]


def test_stage2_pause_after_first_primary_attempt_resumes_and_escalates(kb):
    case = scenario(kb, 1)
    engine, settings, run = case
    enable(settings, cap=1)
    job = dispatch(kb[0], run, "start")

    class PauseAfterFirst(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                self.answer = answer
                if len(self.requests) == 1:
                    response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                    assert response.json()["data"]["phase"] == "pausing"
                return {}
            return answer

        def complete_protocol(self, **kwargs):
            return self.answer

    gateway = PauseAfterFirst()
    with pytest.raises(synthesis_worker.Paused):
        analyze(case, gateway, job=job)
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert len(row.attempts) == 1
        assert row.attempts[0]["outcome"] == "retry_validation"
        assert row.attempts[0]["count_map_batch"] is True
        paused = db.get(Run, run.run_id)
    done = analyze(case, gateway, job=dispatch(kb[0], paused, "resume"))
    assert done.phase == "merged"
    assert done.usage["batches"] == 1
    assert gateway.sizes("extract") == [1, 1]
    with Session(engine) as db:
        saved = db.scalar(select(records.BatchRecord).filter_by(stage="extract"))
        assert len(saved.attempts) == 3
        assert saved.attempts[0]["version"] < saved.attempts[1]["version"]
        assert saved.attempts[1]["count_map_batch"] is False
        assert saved.attempts[1]["outcome"] == "escalate_validation"
        assert saved.attempts[2]["tier"] == "escalation"
        assert saved.attempts[2]["count_map_batch"] is False


def test_stage2_cap_persists_across_version_changing_continuation(kb):
    case = scenario(kb, 2)
    engine, settings, run = case
    enable(settings, cap=1)
    job = dispatch(kb[0], run, "start")

    class SplitThenPauseAfterFallback(Adaptive):
        def __init__(self):
            super().__init__(size=2)
            self.fallback_count = 0
            self.saved_answers = {}

        def result(self, stage, keys, answer):
            if stage == "extract":
                if len(keys) == 2:
                    raise synthesis.OutputCapacityError("finish_length")
                self.saved_answers[tuple(keys)] = answer
                return {}
            return answer

        def complete_protocol(self, *, request, **kwargs):
            self.fallback_count += 1
            info = inspect_request("openai_responses", request)
            keys = tuple(s["id"] for s in json.loads(info["user_content"])["sources"])
            response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
            assert response.json()["data"]["phase"] == "pausing"
            return self.saved_answers[keys]

    gateway = SplitThenPauseAfterFallback()
    with pytest.raises(synthesis_worker.Paused):
        analyze(case, gateway, job=job)
    assert gateway.fallback_count == 1
    with Session(engine) as db:
        paused = db.get(Run, run.run_id)
        v1 = paused.version
    done = analyze(case, gateway, job=dispatch(kb[0], paused, "resume"))
    assert done.version > v1
    assert done.phase == "blocked"
    assert gateway.fallback_count == 1


def test_stage2_fallback_receipt_tampering_and_parent_inheritance(kb):
    from uuid import uuid4

    from semantica_agent.core.errors import AppError

    case = setup(kb)
    engine, settings, run = case
    enable(settings, cap=1)
    gateway = Gateway()
    j = journal(case, gateway)
    node = spec(j)
    assert j.run_node(node).kind == "verified"

    with Session(engine) as db, db.begin():
        parent = db.get(Run, run.run_id)
        child_id = f"child_{uuid4().hex[:10]}"
        child = Run(
            run_id=child_id,
            project_id=parent.project_id,
            task_id=parent.task_id,
            target=parent.target,
            proposal_id=parent.proposal_id,
            revision=parent.revision,
            source=parent.source,
            previous_id=parent.run_id,
            user_id=parent.user_id,
            phase="running",
            version=1,
            frozen=parent.frozen,
            config=parent.config,
            usage={},
        )
        db.add(child)

    with Session(engine) as db:
        child_run = db.get(Run, child_id)
    child_j = journal((engine, settings, child_run), Gateway())
    inherited = child_j.run_node(spec(child_j))
    assert inherited.kind == "verified" and inherited.cached
    with Session(engine) as db:
        child_row = db.scalar(select(records.BatchRecord).filter_by(run_id=child_id))
        assert child_row.attempts == [] and child_row.request_ids == []

    with Session(engine) as db:
        orig_row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id))
        orig_attempts = json.loads(json.dumps(orig_row.attempts))

    with Session(engine) as db, db.begin():
        row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id))
        tampered = json.loads(json.dumps(orig_attempts))
        tampered[-1]["request"] = tampered[-2]["request"]
        row.attempts = tampered
    with pytest.raises(AppError):
        journal(case, gateway).run_node(node)
    with pytest.raises(AppError):
        journal(case, gateway).run_node(spec(journal(case, gateway), root="sibling-a"))

    with Session(engine) as db, db.begin():
        row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id))
        row.attempts = [orig_attempts[0]]
    with pytest.raises(AppError):
        journal(case, gateway).run_node(node)
    with pytest.raises(AppError):
        journal(case, gateway).run_node(spec(journal(case, gateway), root="sibling-b"))

    with Session(engine) as db, db.begin():
        parent = db.get(Run, run.run_id)
        child2_id = f"child_{uuid4().hex[:10]}"
        db.add(
            Run(
                run_id=child2_id,
                project_id=parent.project_id,
                task_id=parent.task_id,
                target=parent.target,
                proposal_id=parent.proposal_id,
                revision=parent.revision,
                source=parent.source,
                previous_id=parent.run_id,
                user_id=parent.user_id,
                phase="running",
                version=1,
                frozen=parent.frozen,
                config=parent.config,
                usage={},
            )
        )
    with Session(engine) as db:
        child2_run = db.get(Run, child2_id)
    with pytest.raises(AppError):
        journal((engine, settings, child2_run), Gateway()).run_node(
            spec(journal((engine, settings, child2_run), Gateway()))
        )


def test_stage2_oversized_fallback_splits_without_consuming_cap(kb):
    case = setup(kb)
    engine, settings, run = case
    enable(settings, cap=1)
    gateway = Gateway()
    calls0 = semantic_batches.Calls(*case, gateway)
    esc0 = calls0.policy.escalation
    model0 = calls0.models[0]
    parent_packet = synthesis.serialize(
        model0.window,
        model0.model,
        "extract",
        dict(inputs=["big-0", "big-1"]),
        disable_thinking=model0.disable_thinking,
    )
    child_packet = synthesis.serialize(
        model0.window,
        model0.model,
        "extract",
        dict(inputs=["small-0"]),
        disable_thinking=model0.disable_thinking,
    )
    parent_info = inspect_request("openai_chat", parent_packet)
    child_info = inspect_request("openai_chat", child_packet)
    parent_bytes = len(
        esc0.prepare(parent_info["system_prompt"], parent_info["user_content"], 3500).body_bytes
    )
    child_bytes = len(
        esc0.prepare(child_info["system_prompt"], child_info["user_content"], 3500).body_bytes
    )
    assert parent_bytes > child_bytes
    tight_input_limit = (child_bytes + parent_bytes) // 2
    budget = settings.platform_model_budgets[FALLBACK]
    settings.platform_model_budgets[FALLBACK] = budget.model_copy(
        update=dict(
            window=3500 + budget.margin + tight_input_limit,
            output=3500,
            synthesis_output=3500,
        )
    )
    j = journal(case, gateway)
    assert j.run_node(spec(j, count=2, root="big")).kind == "split"
    assert len(gateway.fallback) == 0
    assert j.run_node(spec(j, count=1, root="small")).kind == "verified"
    assert len(gateway.fallback) == 1


def test_stage2_preview_digest_invariant_when_only_stage1_enabled(kb):
    from semantica_agent.modules.operations.model_policy import read_policy_snapshot

    case = setup(kb)
    engine, settings, _ = case
    with Session(engine) as db:
        before_snap = read_policy_snapshot(db, settings, stage2=True).policy_digest
    before_config = journal(case, Gateway()).config

    settings.llm_escalation_model = FALLBACK
    settings.llm_escalation_protocol = "openai_chat"
    settings.llm_escalation_reasoning_effort = "medium"
    settings.llm_escalation_stage1_task_cap = 2
    settings.llm_escalation_stage2_run_cap = 0
    settings.platform_model_budgets[FALLBACK] = next(
        iter(settings.platform_model_budgets.values())
    ).model_copy(update=dict(window=64000, output=9000, synthesis_output=3500))

    with Session(engine) as db:
        after_snap = read_policy_snapshot(db, settings, stage2=True).policy_digest
    after_config = journal(case, Gateway()).config
    assert after_snap == before_snap
    assert after_config == before_config
    assert "escalation" not in after_config


@pytest.mark.parametrize("mode", ["malformed_usage", "overrun"])
def test_stage2_policy_refusal_with_malformed_usage_and_overrun_precedence(kb, monkeypatch, mode):
    from test_wave_d3_transport import _FakeConnection

    case = setup(kb)
    enable(case[1], cap=1)
    captures = []
    if mode == "malformed_usage":
        raw = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "content_filter",
                        "message": {
                            "role": "assistant",
                            "content": '{"physical_evidence":[{"dimensions":["PolicyCol"]}]}',
                        },
                    }
                ],
                "usage": [],
            }
        ).encode()
    else:
        raw = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "content_filter",
                        "message": {"role": "assistant", "content": "{}"},
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 999999},
            }
        ).encode()

    def connect(*args, **kwargs):
        cap = {}
        captures.append(cap)
        return _FakeConnection(raw, captured=cap)

    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    j = journal(case, None)
    if mode == "malformed_usage":
        assert j.run_node(spec(j)).kind == "terminal_invalid"
        assert len(captures) == 2
        assert all(c["path"].endswith("/chat/completions") for c in captures)
    else:
        with pytest.raises(synthesis.ResponseBudgetError):
            j.run_node(spec(j))
        assert len(captures) == 1


@pytest.mark.parametrize(
    "probe",
    [
        "rejected_truncation",
        "rejected_cleared",
        "empty_root",
        "unknown_tier",
        "reconciled_retry_truncated",
        "reconcile_substitution",
    ],
)
def test_stage2_receipt_tampering_rejected_truncation_empty_root_and_reconcile(kb, probe):
    from semantica_agent.core.errors import AppError

    case = setup(kb)
    enable(case[1], cap=1)
    if probe in {"rejected_truncation", "rejected_cleared"}:
        gw = Gateway({})
        j = journal(case, gw)
        assert j.run_node(spec(j, root="rej-root")).kind == "terminal_invalid"
        assert len(gw.fallback) == 1
        with Session(case[0]) as db, db.begin():
            row = db.scalars(select(records.BatchRecord)).one()
            if probe == "rejected_truncation":
                row.attempts = [row.attempts[0]]
            else:
                row.attempts = []
                row.request_ids = []
        with pytest.raises(AppError):
            journal(case, gw).run_node(spec(journal(case, gw), root="rej-sibling"))
        assert len(gw.fallback) == 1
    elif probe == "empty_root":
        gw = Gateway()
        j = journal(case, gw)
        node = spec(j, root="ver-root")
        assert j.run_node(node).kind == "verified"
        assert len(gw.fallback) == 1
        with Session(case[0]) as db, db.begin():
            row = db.scalars(select(records.BatchRecord)).one()
            row.attempts = []
            row.request_ids = []
        with pytest.raises(AppError):
            journal(case, gw).run_node(node)
        with pytest.raises(AppError):
            journal(case, gw).run_node(spec(journal(case, gw), root="ver-sibling"))
        assert len(gw.fallback) == 1
    elif probe == "unknown_tier":
        gw = Gateway()
        j = journal(case, gw)
        node = spec(j, root="tier-root")
        assert j.run_node(node).kind == "verified"
        with Session(case[0]) as db, db.begin():
            row = db.scalars(select(records.BatchRecord)).one()
            mutated = json.loads(json.dumps(row.attempts))
            mutated[0]["tier"] = "custom"
            row.attempts = mutated
        with pytest.raises(AppError):
            journal(case, gw).run_node(node)
        with pytest.raises(AppError):
            journal(case, gw).run_node(spec(journal(case, gw), root="tier-sibling"))
    elif probe == "reconciled_retry_truncated":

        class TimeoutOnFallback(Gateway):
            def complete_protocol(self, **kwargs):
                raise TimeoutError("timed out")

        gw = TimeoutOnFallback()
        j = journal(case, gw)
        with pytest.raises(TimeoutError):
            j.run_node(spec(j, root="retry-root"))
        with Session(case[0]) as db, db.begin():
            live = db.get(Run, case[2].run_id)
            records.reconcile(db, live, ack=True)
            row = db.scalars(select(records.BatchRecord).filter_by(run_id=live.run_id)).one()
            assert row.state == "retry" and row.request_ids
            row.attempts = [row.attempts[0]]
        with pytest.raises(AppError):
            journal(case, Gateway()).run_node(spec(journal(case, Gateway()), root="retry-sibling"))
    else:

        class TimeoutOnFallback(Gateway):
            def complete_protocol(self, **kwargs):
                raise TimeoutError("timed out")

        gw = TimeoutOnFallback()
        j = journal(case, gw)
        with pytest.raises(TimeoutError):
            j.run_node(spec(j, root="sent-root"))
        with Session(case[0]) as db, db.begin():
            row = db.scalars(select(records.BatchRecord)).one()
            assert row.state == "sent" and row.attempts[-1]["tier"] == "escalation"
            row.request_ids = ["forged-receipt-id"]
        with Session(case[0]) as db:
            live = db.get(Run, case[2].run_id)
            with pytest.raises(AppError) as err:
                records.reconcile(db, live, ack=False)
            assert err.value.code == "SYNTHESIS_UNRESOLVED"
            still_sent = db.scalars(select(records.BatchRecord).filter_by(run_id=live.run_id)).one()
            assert still_sent.state == "sent" and still_sent.attempts[-1]["tier"] == "escalation"


@pytest.mark.parametrize("interrupt_mode", ["abort_unsent", "reconcile_unsent"])
def test_stage2_reconciled_retry_interrupted_before_dispatch_resumes(
    kb, monkeypatch, interrupt_mode
):
    case = setup(kb)
    engine, settings, run = case
    enable(settings, cap=1)

    class TimeoutFirst(Gateway):
        def __init__(self):
            super().__init__()
            self.timed_out = False

        def complete(self, *, request, **kwargs):
            if not self.timed_out:
                self.timed_out = True
                raise TimeoutError("timed out")
            self.primary.append(request)
            return synthesis.Answer({"ok": True}, dict(prompt_tokens=10, completion_tokens=4))

    gw = TimeoutFirst()
    j1 = journal(case, gw)
    node = spec(j1, root="rec-resume")
    with pytest.raises(TimeoutError):
        j1.run_node(node)

    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        records.reconcile(db, live, ack=True)
        live.version += 1
        row = db.scalars(select(records.BatchRecord).filter_by(run_id=live.run_id)).one()
        expected_ids = list(row.request_ids)
        assert row.state == "retry" and row.attempts[-1]["reconciled"] and expected_ids

    with Session(engine) as db:
        v2_run = db.get(Run, run.run_id)
    j2 = journal((engine, settings, v2_run), gw)
    if interrupt_mode == "abort_unsent":
        monkeypatch.setattr(
            j2.calls,
            "invoke_request",
            lambda *a, **kw: (_ for _ in ()).throw(synthesis.PreDispatchError("interrupted")),
        )
        with pytest.raises(synthesis.PreDispatchError):
            j2.run_node(spec(j2, root="rec-resume"))
        with Session(engine) as db, db.begin():
            row = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).one()
            assert row.state == "retry" and row.request_ids == expected_ids
            row.usage = {}
            live = db.get(Run, run.run_id)
            live.version += 1
    else:
        monkeypatch.setattr(
            j2.calls,
            "invoke_request",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("crash before reserve")),
        )
        with pytest.raises(RuntimeError):
            j2.run_node(spec(j2, root="rec-resume"))
        with Session(engine) as db, db.begin():
            live = db.get(Run, run.run_id)
            records.reconcile(db, live, ack=False)
            row = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).one()
            assert row.state == "retry" and row.request_ids == expected_ids
            live.version += 1

    with Session(engine) as db:
        v3_run = db.get(Run, run.run_id)
    j3 = journal((engine, settings, v3_run), gw)
    outcome = j3.run_node(spec(j3, root="rec-resume"))
    assert outcome.kind == "verified" and not outcome.cached


def test_stage2_primary_alias_overrun_blocks_without_escalation(kb, monkeypatch):
    from test_wave_d3_transport import _envelope, _FakeConnection

    case = setup(kb)
    enable(case[1], cap=1)
    j = journal(case, None)
    node = spec(j, root="alias-overrun")
    max_tokens = json.loads(node.call["request_bytes"])["max_tokens"]
    captures = []

    def connect(*args, **kwargs):
        cap = {}
        captures.append(cap)
        raw = _envelope(
            "openai_chat",
            "invalid",
            usage={"input_tokens": 5, "output_tokens": max_tokens + 1},
        )
        return _FakeConnection(raw, captured=cap)

    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    with pytest.raises(synthesis.ResponseBudgetError):
        j.run_node(node)
    assert len(captures) == 1
    assert captures[0]["path"].endswith("/chat/completions")


@pytest.mark.parametrize(
    "sparse_usage",
    [
        {"prompt_tokens": None, "completion_tokens": None},
        {"prompt_tokens": None, "completion_tokens": "bad"},
        {"prompt_tokens": "bad", "completion_tokens": None},
    ],
)
def test_stage2_primary_sparse_null_usage_does_not_leave_sent(kb, monkeypatch, sparse_usage):
    from test_wave_d3_transport import _FakeConnection

    case = setup(kb)
    enable(case[1], cap=1)
    raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": '{"ok":true}'},
                }
            ],
            "usage": sparse_usage,
        }
    ).encode()
    monkeypatch.setattr(
        "http.client.HTTPSConnection",
        lambda *args, **kwargs: _FakeConnection(raw),
    )
    j = journal(case, None)
    outcome = j.run_node(spec(j, root="sparse-null"))
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state != "sent"
    if sparse_usage["completion_tokens"] == "bad":
        assert outcome.kind == "terminal_invalid"
    else:
        assert outcome.kind == "verified"


@pytest.mark.parametrize(
    "case_kind",
    ["oversized_malformed_json", "oversized_padded_valid_json", "trunc_malformed_usage_list"],
)
def test_stage2_primary_content_limit_and_truncated_malformed_usage_split_immediately(
    kb, monkeypatch, case_kind
):
    from test_wave_d3_transport import _FakeConnection

    case = setup(kb)
    enable(case[1], cap=1)
    for model_name, budget in list(case[1].platform_model_budgets.items()):
        case[1].platform_model_budgets[model_name] = budget.model_copy(
            update=dict(synthesis_response_bytes=65_536)
        )
    j = journal(case, None)
    node = spec(j, count=2, root="cap-order")
    if case_kind == "oversized_malformed_json":
        raw = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "{" + ("x" * 70_000)},
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 10},
            }
        ).encode()
    elif case_kind == "oversized_padded_valid_json":
        raw = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": (" " * 70_000) + '{"ok":true}'},
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 10},
            }
        ).encode()
    else:
        raw = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": '{"partial":1'},
                    }
                ],
                "usage": [],
            }
        ).encode()
    captures = []

    def connect(*args, **kwargs):
        cap = {}
        captures.append(cap)
        return _FakeConnection(raw, captured=cap)

    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    outcome = j.run_node(node)
    assert outcome.kind == "split"
    assert outcome.reason == (
        "finish_length" if case_kind == "trunc_malformed_usage_list" else "content_bytes"
    )
    assert len(captures) == 1
    assert captures[0]["path"].endswith("/chat/completions")
