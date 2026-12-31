import json
from dataclasses import replace
from hashlib import sha256

import pytest
from test_stage1_adaptive_execution import receipts
from test_stage1_obligation_repair import resume, stop_after_retry, warehouse_project
from test_stage1_semantic_v2 import MODELS, run, second
from test_stage1_semantic_v2 import env as env
from test_stage1_wave_b import span
from test_wave_g_spans import args

from semantica_agent.core.structured_output import StructuredOutputProfile
from semantica_agent.modules.distillation import semantic_verify
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.checkpoints import Stage1Profile, patch_request_format
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    serialize_semantic_request,
)
from semantica_agent.modules.documents.semantic_extraction import disclosed


@pytest.mark.parametrize("stage", ["audit_w1", "audit_repair_w1"])
@pytest.mark.parametrize("restart", [False, True])
def test_incomplete_obligation_link_targeted_retry(env, monkeypatch, stage, restart):
    client, _, gateway = env
    second(client)
    if "repair" in stage:
        gateway.mode = "repair"
    original = gateway.call_semantic_stage
    calls = []
    expected_retry = None

    def respond(**kwargs):
        nonlocal expected_retry
        answer = original(**kwargs)
        if kwargs["stage"] == stage and kwargs["model"] == MODELS[1]:
            calls.append(kwargs["payload"])
            if len(calls) == 1:
                code = "incomplete_obligation_link"
                correction = dict(
                    failure_code=code, instruction=migration._WAVE10_AUDIT_CORRECTIONS[code]
                )
                expected_retry = serialize_semantic_request(
                    model=kwargs["model"],
                    budget=kwargs["budget"],
                    audit=True,
                    system_prompt=kwargs["system_prompt"],
                    disable_thinking=kwargs["disable_thinking"],
                    payload=dict(calls[0], correction=correction),
                )
                answer["verdicts"][-1].update(dispositions=[], repair_hints=["rejected-text"])
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    with monkeypatch.context() as patch:
        if restart:
            stop_after_retry(patch)
        task, audit = run(env, "# A\n# B")
    if restart:
        assert audit is None and len(calls) == 1
        task, audit = resume(env, task)
    assert audit and task["stage"] == "staged_candidate", task
    first, retry = calls
    assert "correction" in retry
    correction = retry["correction"]
    assert correction["failure_code"] == "incomplete_obligation_link"
    assert retry == dict(first, correction=correction)
    for word in ("exactly one disposition", "COVERED", "MISSING", "PASS"):
        assert word in correction["instruction"]
    for source in retry["sources"]:
        assert source["allowed_obligation_aliases"] == ["o1"]
        assert source["allowed_claim_aliases"] == ["m1"]
    assert MODELS[2] not in json.dumps(retry) and "rejected-text" not in json.dumps(retry)
    marker, completed = [
        r for r in receipts(env) if r["stage"] == stage and r["role"] == "verifier_1"
    ]
    assert marker["kind"] == "validation_retry"
    assert marker["node_digest"] == completed["node_digest"]
    assert completed["request_sha256"] == sha256(expected_retry).hexdigest()
    assert marker["diagnostic"]["source_ids"] == ["p1_s2"]
    assert "rejected-text" not in json.dumps(marker)
    assert resume(env, task)[1] == audit and len(calls) == 2


def test_inventory_invalid_range_stays_blind(env, monkeypatch):
    gateway = env[2]
    original = gateway.call_semantic_stage
    requests = []

    def respond(**kwargs):
        answer = original(**kwargs)
        if kwargs["stage"].startswith("inventory") and kwargs["model"] == MODELS[1]:
            requests.append((kwargs["system_prompt"], kwargs["payload"]))
            if len(requests) == 1:
                answer["inventories"][0]["obligations"][0]["evidence"] = dict(lines=[2, 2])
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "A")
    assert audit and not audit["verification_diffs"], task
    first, retry = requests
    assert first == retry
    prompt, payload = first
    assert "absolute line IDs" in prompt and "placeholder" in prompt
    assert set(payload) == {"sources", "context"}
    assert not {"claims", "candidates", "own_inventory"}.intersection(payload["sources"][0])
    assert any(r.get("diagnostic", {}).get("reason") == "invalid_range" for r in receipts(env))


@pytest.mark.parametrize("verdict", ["INCOMPLETE", "invalid", "invalid_json"])
def test_audit_retry_exhaustion_and_explicit_incomplete_fail_closed(env, monkeypatch, verdict):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = True
    second(client)
    original = gateway.call_semantic_stage
    calls = []

    def respond(**kwargs):
        answer = original(**kwargs)
        if kwargs["stage"] == "audit_w1" and kwargs["model"] == MODELS[2]:
            calls.append(kwargs["payload"])
            vote = answer["verdicts"][0]
            if verdict == "invalid_json" and len(calls) == 2:
                raise DualModelCallError(
                    stage="audit_w1", code="MIGRATION_MODEL_INVALID_JSON", message="invalid"
                )
            if verdict != "INCOMPLETE":
                vote["dispositions"] = []
            else:
                vote["verdict"] = verdict
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "# A\n# B")
    assert not task["partial_quarantine"] and task["stage"] != "staged_candidate"
    if verdict != "INCOMPLETE":
        assert len(calls) == 2 and audit is None
        assert task["error_code"] == (
            "MODEL_RESPONSE_INVALID" if verdict == "invalid" else "MIGRATION_MODEL_INVALID_JSON"
        )
        assert calls[-1]["correction"]["failure_code"] == "incomplete_obligation_link"
    else:
        assert len(calls) == 1 and len(audit["verified_mentions"]) == 1
        assert audit["semantic_audit"]["quarantine_denial_reason"] == "incomplete_verdict"
        assert audit["_stage1_diagnostics"] == [
            dict(
                source_id="p1_s1", stage="audit_w1", role="verifier_2", reason="incomplete_verdict"
            )
        ]
        assert "_stage1_diagnostics" not in task


@pytest.mark.parametrize("stage", ["audit_w1", "audit_repair_w1"])
@pytest.mark.parametrize("bad_dispositions", [[], None])
def test_mixed_incomplete_and_malformed_sibling_fails_closed_without_retry(
    env, monkeypatch, stage, bad_dispositions
):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = True
    second(client)
    original = gateway.call_semantic_stage
    calls = []

    def respond(**kwargs):
        answer = original(**kwargs)
        if "repair" in stage and kwargs["stage"] == "audit_w1" and kwargs["model"] == MODELS[1]:
            for vote in answer["verdicts"]:
                vote.update(
                    verdict="FAIL_REPAIRABLE",
                    defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    repair_hints=["restore condition"],
                )
        if kwargs["stage"] == stage and kwargs["model"] == MODELS[1]:
            assert len(answer["verdicts"]) == 2
            calls.append(kwargs["payload"])
            if len(calls) == 1:
                answer["verdicts"][0]["verdict"] = "INCOMPLETE"
                answer["verdicts"][1]["dispositions"] = bad_dispositions
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "# A\n# B")
    assert len(calls) == 1
    assert audit is None
    assert task["error_code"] == "MODEL_RESPONSE_INVALID"
    assert not task["partial_quarantine"] and task["stage"] != "staged_candidate"
    node_receipts = [r for r in receipts(env) if r["stage"] == stage and r["role"] == "verifier_1"]
    assert [r["kind"] for r in node_receipts] == ["terminal"]
    assert node_receipts[0]["diagnostic"]["reason"] == "incomplete_verdict_mixed"
    # Restart / retry must preserve the terminal fail-closed outcome without reissuing.
    resumed_task, resumed_audit = resume(env, task)
    assert resumed_audit is None
    assert resumed_task["error_code"] == "MODEL_RESPONSE_INVALID"
    assert len(calls) == 1


def test_rejected_mapping_sibling_restriction_provenance():
    blocked, private, tokens = set(), set(), []
    candidate = dict(
        lines=1,
        term="x",
        summary="x",
        proposed_table_ref="absent_ref",
        proposed_column="local_ref",
        proposed_predicate="x > 1",
    )
    source = dict(
        source_id="s1",
        candidates=[candidate],
        claims=[dict(lines=1, term="x", type="definition", claim="x > 1")],
    )
    cleaned = migration._clean_warehouse_reply(
        dict(sources=[source]),
        private,
        tokens,
        patch=False,
        spans=[span("s1", "local_ref x > 1\nabsent_ref")],
        blocked_sources=blocked,
    )
    assert blocked == {"s1"} and private == {"absent_ref"}
    assert disclosed("absent_ref", (), tokens=tokens)
    assert not disclosed("local_ref x > 1", (), tokens=tokens)
    assert not set(migration.MAPPING_FIELDS).intersection(cleaned["sources"][0]["candidates"][0])


@pytest.mark.parametrize("propagate", [False, True])
def test_physical_blocker_cannot_be_quarantined(env, monkeypatch, propagate):
    warehouse_project(env)
    client, settings, gateway = env
    second(client)
    settings.zone_a_partial_quarantine_enabled = True
    original = gateway.call_semantic_stage

    def respond(**kwargs):
        answer = original(**kwargs)
        if kwargs["stage"] == "extract" and answer["sources"][0]["source_id"] == "p1_s1":
            answer["sources"][0]["candidates"] = [
                dict(term="A", summary="A", lines=1, proposed_table_ref="unconfirmed_ref")
            ]
            if propagate:
                answer["sources"][1]["claims"][0]["term"] = "unconfirmed_ref"
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "\n".join(f"# A{i}" for i in range(21)))
    assert len(audit["verified_mentions"]) == (19 if propagate else 20)
    assert "FABRICATED_MAPPING_BLOCKED" in {d["code"] for d in audit["verification_diffs"]}
    reason = "invalidated_sources" if propagate else "non_quarantinable_defect"
    assert audit["semantic_audit"]["quarantine_denial_reason"] == reason
    origins = {d["source_id"]: d["reason"] for d in audit["_stage1_diagnostics"]}
    assert origins["p1_s1"] == "candidate_mapping_blocked"
    if propagate:
        assert origins["p1_s2"] == "invalidated_source"
    assert not task["partial_quarantine"] and task["stage"] != "staged_candidate"
    assert "unconfirmed_ref" not in json.dumps(audit)


# Captured from 3d1306b before Wave 10. Each body digest covers all modes and stages in order.
@pytest.mark.parametrize(
    "profile,project,digest,bodies",
    [
        (
            Stage1Profile.PRE_WAVE9A,
            "knowledge_only",
            "ce75f3687d6493015c963af32bc4329dca4b2d83d08b13b9cabdeeee9108f6fb",
            "cedb76817ada72673ed8bdee9027da11fa5b8c7765ffe9ae359048eb8a0c8394",
        ),
        (
            Stage1Profile.PRE_WAVE9A,
            "warehouse",
            "c462aab70ade5e4b91b9ee8866a506066fc666d00d30d6bc859e42e2a304cf29",
            "b6326b00fc17b3f8ca55ec6d052c6d91132d689b9c37444abed36e4f091b00d9",
        ),
        (
            Stage1Profile.WAVE9A,
            "knowledge_only",
            "0d9ab0677e5e663f3e3f179727e262a2979a21c550145575c9794338c41ad679",
            "1b6445d69af86a353b58707ce40853a303c09e7f35bcf707bfa9291c303beba8",
        ),
        (
            Stage1Profile.WAVE9A,
            "warehouse",
            "39b7fdd045f0d33190ddbed1e6de1259b6c7dd725862936e54c3ae7ad533bd41",
            "dc8f4107f5103b869a1080f2adfb35e38ce76cff007d33a548637c6bfe7b5840",
        ),
    ],
)
def test_pre_wave10_patch_checkpoint_replay(profile, project, digest, bodies):
    inputs = (*args(["# A", "x"])[:-1], project)
    policy = inputs[1]
    policy.require_dual_verification = lambda: None
    pieces, matched, _ = migration.prepare_task_plan(*inputs, frozen_replacement_digest=digest)
    assert pieces.profile == profile and matched == digest
    with patch_request_format(profile=pieces.profile):
        assert request_bodies(policy, project) == bodies
    assert migration.prepare_task_plan(*inputs)[1] != digest
    assert request_bodies(policy, project, current=True) != bodies


def request_bodies(policy, project, current=False):
    bodies = sha256()
    knowledge = project == "knowledge_only"
    schema = migration.KnowledgeRepairWireV3 if knowledge else migration.Stage1RepairWireV3
    for mode in ("prompt", "json_schema", "forced_tool"):
        output = StructuredOutputProfile(
            preferred_mode=mode, schema_name="test", schema_version="1", tool_name="emit"
        )
        for kind in ("extract", "inventory", "audit", "repair", "cross_piece_audit"):
            primary = kind in ("extract", "repair")
            model = replace(
                policy.primary if primary else policy.verifiers[0], structured_output_profile=output
            )
            payload = dict(sources=[dict(id="s1", rows=[[1, "x"]])], project_type=project)
            if kind == "cross_piece_audit":
                payload = dict(pieces=[payload])
            params, _, _ = migration._request(
                model, kind, payload, patch_schema=schema if kind == "repair" else None
            )
            bodies.update(params["prepared"].body_bytes)
            prompt = params["system_prompt"]
            if current and primary:
                assert "independently meaningful table rows" in prompt
                assert "quoted arguments" in prompt and "placeholder" in prompt
                assert ("smallest complete supporting range" in prompt) == (not knowledge)
                assert ("proposed_table_ref" in prompt) == (not knowledge)
            if current and kind == "inventory":
                assert "absolute line IDs" in prompt and "placeholder" in prompt
    return bodies.hexdigest()


@pytest.mark.parametrize("profile", [Stage1Profile.PRE_WAVE9A, Stage1Profile.WAVE9A])
@pytest.mark.parametrize("warehouse", [False, True])
def test_historical_retry_resumes_with_original_decision(env, monkeypatch, profile, warehouse):
    if warehouse:
        warehouse_project(env)
    gateway = env[2]
    original = gateway.call_semantic_stage
    requests = []

    def respond(**kwargs):
        answer = original(**kwargs)
        requests.append((kwargs["system_prompt"], kwargs["payload"]))
        if kwargs["stage"] == "audit_w1" and len(requests) == 4:
            answer["verdicts"][0]["dispositions"] = []
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    with patch_request_format(profile=profile), monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = run(env, "A")
    assert audit is None and len(requests) == 4
    task, audit = resume(env, task)
    assert task["stage"] == "staged_candidate" and len(audit["verified_mentions"]) == 1
    assert len(requests) == 6 and requests[3] == requests[4]
    assert "correction" not in requests[4][1]
    assert resume(env, task)[1] == audit and len(requests) == 6


@pytest.mark.parametrize("unresolved", [False, True])
def test_only_remaining_source_becomes_unresolved(env, monkeypatch, unresolved):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = True
    second(client)
    original = gateway.call_semantic_stage

    def respond(**kwargs):
        answer = original(**kwargs)
        if kwargs["stage"] == "extract":
            row = answer["sources"][1]
            row["claims"] = [
                dict(row["claims"][0], term=f"x{i}", claim=f"x{i}", lines=i + 2) for i in range(6)
            ]
        if kwargs["model"] == MODELS[2]:
            for vote in answer.get("verdicts", []):
                if unresolved or vote["source_id"] == "p1_s1":
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        defects=[dict(code="UNRESOLVED_REFERENCE", obligation_id="o1")],
                    )
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "# A\n# x0\nx1\nx2\nx3\nx4\nx5")
    assert audit, (task["error_code"], [r.get("diagnostic") for r in receipts(env)])
    assert len(audit["verified_mentions"]) == (0 if unresolved else 6), task
    assert task["partial_quarantine"] == (not unresolved)
    if unresolved:
        assert audit["semantic_audit"]["quarantine_denial_reason"] == "no_remaining_mentions"


def test_verified_predicate_rows_reach_variant_planner(env):
    from test_wave9d_four_layer_materialization import EXAMPLE, REQUIRED, variant

    warehouse_project(env)
    env[2].kind = "FILTER"
    env[2].changes = dict(statement_type="filter")
    task, audit = run(env, EXAMPLE)
    assert audit and not audit["verification_diffs"], task
    (row,) = audit["verified_mentions"]
    assert row["summary_claim"] == EXAMPLE
    for missing in ((), (0,)):
        plan = variant([row["summary_claim"], REQUIRED], missing=missing)
        plan.build()
        metric = plan.claims[0]
        if missing:
            assert metric.blocker_code == "FILTER_EVIDENCE_MISMATCH"
        else:
            assert [f.kind for f in metric.delivered_facts] == ["example", "required"]
            assert len(plan.assets[metric.ref].payload["required_filters"]) == 1


def test_stage2_frozen_contract_hashes():
    assert semantic_verify.PROTOCOL_V3 == "verify-v3"
    assert semantic_verify.RULES_V3 == "semantic-v15"
    assert [sha256(p.encode()).hexdigest() for p in semantic_verify.PROMPTS] == [
        "c23428662ada93c31f7ae0f27c0c22ee6e0bcaa94e901d62ed015534247e8956",
        "b1590dbc65d169bb3d1714f886c3551b8edd358e698beb8e4bd35b3b26127bed",
        "44eab6253b8f0be7279bdf96a3279a763d3f16fe6457c895e0d3b4fefd333e53",
        "e509446155aa7249a303e10d69c4cb63c86cd35a57c853bf2868df4292bbbdab",
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91",
    ]
