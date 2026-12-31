import pytest
from test_stage1_adaptive_execution import receipts
from test_stage1_obligation_repair import resume, stop_after_retry
from test_stage1_semantic_v2 import BUDGET, MODELS, ZONE, extraction, run, second
from test_stage1_semantic_v2 import env as env
from test_stage1_wave_b import span
from test_wave_g_spans import args as plan_args

from semantica_agent.core.structured_output import StructuredOutputProfile
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.semantic_extraction import trace_defects
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.modules.operations.model_policy import ModelSpec
from semantica_agent.semantic_audit import wire
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory


def test_temporal_contract_on_both_routes_and_patch_repair():
    prompts = list(migration._PATCH_PROMPTS.values())
    for family in (migration.PROMPTS, migration._KNOWLEDGE_PROMPTS):
        prompts.extend([family["extract"], family["repair"]])
    for prompt in prompts:
        for phrase in (
            "temporal_change=true",
            "observation periods",
            "time filters",
            "historical descriptions",
            "unresolved_reason",
            "explicit effective_from",
            "non-empty scope",
            "process, scenario, reference, or skip",
        ):
            assert phrase in prompt


@pytest.mark.parametrize("unresolved", [False, True])
def test_observation_window_and_unresolved_transition(unresolved):
    text = (
        "Rule changes at an unspecified date" if unresolved else "Observe 2025-01-01 to 2025-01-02"
    )
    source = span("s1", text)
    row = dict(source_id="s1")
    if unresolved:
        row.update(unresolved_reason="Effective start unknown")
    else:
        row.update(
            claims=[dict(lines=1, term="x", claim=text, type="filter", temporal_change=False)]
        )
    result = materialize_extract_v3(
        Stage1ExtractWireV3(sources=[row]),
        version_id="v",
        spans=[source],
        evidence=wire.EvidenceIndex([source]),
    )
    if unresolved:
        assert not result.mentions and result.unresolved_items[0].reason == row["unresolved_reason"]
    else:
        assert result.mentions[0].triage_category == "DEFINITIONAL"
        assert result.mentions[0].effective_from is None


@pytest.mark.parametrize(
    "fields,reason",
    [
        (dict(scope="A"), "incomplete_temporal_route"),
        (dict(effective_from="2025-01-01"), "incomplete_temporal_route"),
        (dict(type="reference"), "invalid_temporal_route"),
    ],
)
def test_temporal_retry_replays_from_checkpoint(env, monkeypatch, fields, reason):
    gateway = env[2]
    original = gateway.call_semantic_stage
    calls = []

    def respond(*, stage, payload, **kwargs):
        answer = original(stage=stage, payload=payload, **kwargs)
        if stage == "extract":
            calls.append(payload)
            if len(calls) == 1:
                answer["sources"][0]["claims"][0].update(temporal_change=True, **fields)
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = run(env, "Observe A from 2025-01-01 to 2025-01-02")
    assert audit is None and len(calls) == 1
    task, audit = resume(env, task)
    assert audit is not None, task
    first, retry = calls
    correction = retry["correction"]
    assert correction["failure_code"] == reason
    assert "temporal_change" in correction["instruction"]
    assert retry == dict(first, correction=correction)
    a, b = [row for row in receipts(env) if row["stage"] == "extract"]
    assert a["node_digest"] == b["node_digest"]
    assert a["request_sha256"] != b["request_sha256"]
    assert resume(env, task)[1] is not None and len(calls) == 2


@pytest.mark.parametrize("mode", ["json_schema", "forced_tool", "prompt"])
def test_inventory_request_uses_profile(mode):
    profile = StructuredOutputProfile(
        preferred_mode=mode, schema_name="test", schema_version="1", tool_name="emit"
    )
    model = ModelSpec("verifier_1", "v", BUDGET, False, 100000, structured_output_profile=profile)
    payload = dict(sources=[dict(id="s1", rows=[[1, "x"]])])
    params, digest, _ = migration._request(model, "inventory", payload)
    prompt = params["system_prompt"]
    assert params["prepared"].request_sha256 == digest
    assert params["payload"] == payload
    if mode == "prompt":
        assert wire.INVENTORY_LITERAL_GUIDANCE in prompt
    else:
        assert "omit " not in prompt.lower() and "omission" not in prompt.lower()
        assert wire.inventory_literal_guidance(strict=True) in prompt
        assert "unused field to null" in prompt


def test_strict_inventory_evidence_has_only_one_key():
    prompt = migration._STRICT_INVENTORY
    assert "unused evidence pointer to null" not in prompt.lower()
    assert '{"lines": [start, end]}' in prompt and '{"ref": "..."}' in prompt
    assert "never both keys" in prompt
    evidence = dict(lines=[1, 1])
    fact = dict(
        kind="FACT", polarity="REQUIRED", evidence=evidence, value_ref=None, value_or_operator="x"
    )
    rows = [dict(source_id="s1", obligations=[fact])]
    wire.InventoryWireV3(inventories=rows)
    evidence["ref"] = None
    with pytest.raises(ValueError, match="extra_forbidden"):
        wire.InventoryWireV3(inventories=rows)


@pytest.mark.parametrize("alias", [True, False])
def test_literal_must_belong_to_source_and_whole_token(alias):
    index = wire.EvidenceIndex([span("s1", "123"), span("s2", "4 5", 2)])
    foreign = index.payload("s2")["literals"][-1][0]
    value = dict(value_ref=foreign) if alias else dict(value_or_operator="23")
    fact = dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=1), **value)
    inventory = wire.InventoryWireV3(inventories=[dict(source_id="s1", obligations=[fact])])
    with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
        wire.materialize_inventory_v3(
            inventory, role="verifier_1", sources=index, expected_source_ids=("s1",)
        )


def test_ungrounded_retry_keeps_blind_inventory(env, monkeypatch):
    gateway = env[2]
    original = gateway.call_semantic_stage
    calls = []

    def respond(*, stage, model, payload, **kwargs):
        answer = original(stage=stage, model=model, payload=payload, **kwargs)
        if stage.startswith("inventory") and model == MODELS[1]:
            calls.append(payload)
            answer["inventories"][0]["obligations"][0]["value_or_operator"] = (
                "23" if len(calls) == 1 else "123"
            )
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "A 123")
    assert audit is not None and not audit["verification_diffs"], task
    first, retry = calls
    correction = retry["correction"]
    assert retry == dict(first, correction=correction)
    assert correction["failure_code"] == "ungrounded_literal"
    for phrase in (
        "value_ref=null",
        "value_or_operator=null",
        "both to null",
        "exact contiguous",
        "Preserve every obligation",
    ):
        assert phrase in correction["instruction"]


PREDICATE = "x <= F('<t>', '%Y-%m-%d %H:%M:%S')"


@pytest.mark.parametrize(
    "predicate,annotation,valid",
    [
        (PREDICATE, "sample value: example only", True),
        (PREDICATE.replace("%m", "%M"), "sample value: example only", False),
        (PREDICATE.replace("<t>", "<u>"), "sample value: example only", False),
        (PREDICATE.replace("<=", "<"), "sample value: example only", False),
        (PREDICATE.replace("x", "y"), "sample value: example only", False),
        (PREDICATE, "sample value", False),
        ("", "sample value: example only", False),
    ],
)
def test_predicate_and_annotation_are_both_required(predicate, annotation, valid):
    assert_predicate(predicate, "sample value (example only)", annotation, valid)


@pytest.mark.parametrize(
    "source,linked",
    [
        (PREDICATE, f"NOT ({PREDICATE})"),
        (PREDICATE, f"{PREDICATE} OR z"),
        (f"z = 'A' AND {PREDICATE}", PREDICATE),
        (PREDICATE, PREDICATE.replace("<t>", "<ｔ>")),
        (PREDICATE, PREDICATE.replace("%Y", "%Ｙ")),
        (PREDICATE.replace("<t>", "<ｔ>"), PREDICATE),
    ],
)
def test_predicate_cell_must_survive_intact(source, linked):
    assert_predicate(
        linked, "sample value (example only)", "sample value: example only", False, cell=source
    )


@pytest.mark.parametrize(
    "suffix,annotation,valid",
    [
        ("sample value (example only)", "sample value: example only", True),
        ("value (example only)", "value: example only", False),
        ("G (a, b)", "G: a, b", False),
        ("G (a-b)", "G: a-b", False),
        ("G(a, b)", "G: a, b", False),
        ("G(a-b)", "G: a-b", False),
        ("sample value (a AND b)", "sample value: a AND b", False),
        ("sample value (a)", "sample value: a", False),
        ("说明（a, b）", "说明：a, b", False),
        ("G (a, b)", "G (a, b)", True),
        ("说明（值仅示例）", "说明：值仅示例", True),
        ("说明（值仅示例）", "说明：值", False),
        ("G(y)", "G: y", False),
        ("G (y)", "G: y", False),
    ],
)
def test_annotation_is_distinct_from_a_calculation(suffix, annotation, valid):
    assert_predicate(PREDICATE, suffix, annotation, valid)


def test_quoted_argument_is_exact_even_beside_an_unchanged_call():
    assert_predicate(PREDICATE.replace("%Y", "%Ｙ"), "G (a, b)", "G (a, b)", False)


def test_predicate_placeholder_is_case_sensitive():
    assert_predicate(
        PREDICATE.replace("<t>", "<T>"),
        "sample value (example only)",
        "sample value: example only",
        False,
    )


def test_predicate_cannot_move_to_exceptions():
    assert_predicate(
        PREDICATE, "sample value (example only)", "sample value: example only", False, exclude=True
    )


def assert_predicate(predicate, suffix, annotation, valid, *, exclude=False, cell=PREDICATE):
    source = f"{cell} | {suffix}"
    claim = extraction(annotation)[1].mentions[0]
    claim.statement_type = "filter"
    if exclude:
        claim.exceptions = [predicate]
    elif predicate:
        claim.conditions = [predicate]
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[dict(id="o", kind="FILTER", source_span=source, polarity="REQUIRED")],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=["m"])],
    )
    defects = list(trace_defects(inventory, vote, {"m": claim}))
    assert (not defects) == valid, defects
    if not valid:
        assert "FORMULA_OR_UNIT_DRIFT" in {d.code for d in defects}


def test_new_patch_digest_tracks_strict_inventory_and_temporal_corrections(monkeypatch):
    _, policy, _, _, *identity = plan_args(["# A", "x"])

    def digest():
        return migration.plan_digest_v3(policy, *identity, [])

    current = digest()
    with monkeypatch.context() as patch:
        patch.setattr(migration, "_STRICT_INVENTORY", migration.PROMPTS["inventory"])
        assert digest() != current
    with monkeypatch.context() as patch:
        patch.delitem(migration._STAGE_CORRECTIONS, "extract")
        assert digest() != current
    prompts = migration._KNOWLEDGE_PROMPTS
    previous = prompts["extract"].replace(migration._TEMPORAL_GUIDANCE + "\n", "")
    monkeypatch.setitem(prompts, "extract", previous)
    assert digest() != current


def test_pre_wave9a_patch_checkpoint_reuses_completed_calls(env, monkeypatch):
    client, _, gateway = env
    encode = migration.canonical_bytes
    plans = []

    def historical_bytes(data):
        if (
            isinstance(data, dict)
            and data.get("repair") == "obligation-patch-v1"
            and "prompts" in data
        ):
            data = data.copy()
            data.pop("strict_inventory", None)
            data.pop("corrections", None)
            plans.append(data)
        return encode(data)

    # Recreate the saved identity and actual request bytes independently of resume selection.
    with monkeypatch.context() as patch:
        patch.setattr(migration, "canonical_bytes", historical_bytes)
        for prompts in (migration._KNOWLEDGE_PROMPTS, migration._PATCH_PROMPTS):
            for key, prompt in prompts.items():
                patch.setitem(prompts, key, prompt.replace(migration._TEMPORAL_GUIDANCE + "\n", ""))
        gateway.mode = "timeout"
        task, audit = run(env)
    assert plans and audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    completed = [call for call in gateway.calls if not call[0].startswith("audit")]
    assert [stage for stage, _, _ in completed] == ["extract", "inventory_w1", "inventory_w1"]
    gateway.mode = ""
    retry = client.post(
        f"{ZONE}/migration-tasks/{task['task_id']}/retry",
        params=dict(reconciled_call_id=task["outstanding_call_id"]),
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["task_id"] == task["task_id"]
    task, audit = resume(env, task)
    assert audit is not None and task["stage"] == "staged_candidate", task
    assert [call for call in gateway.calls if not call[0].startswith("audit")] == completed


def test_question_owner_denial_exposes_only_counts(env, monkeypatch):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = True
    second(client)
    original = gateway.call_semantic_stage

    def respond(*, stage, model, **kwargs):
        answer = original(stage=stage, model=model, **kwargs)
        if stage == "extract":
            answer["questions"] = [
                dict(
                    category="formula",
                    question="A or B?",
                    impact="A differs",
                    left_line=1,
                    right_line=2,
                )
            ]
        if model == MODELS[2]:
            for vote in answer.get("verdicts", []):
                if vote["source_id"] == "p1_s2":
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    )
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "# A\n# B")
    assert not task["partial_quarantine"] and not audit["business_questions"]
    receipt = audit["semantic_audit"]
    assert receipt["quarantine_denial_reason"] == "business_questions_present"
    assert receipt["question_diagnostics"] == dict(
        generated=1, accepted=0, blocked_owner=1, withheld=0
    )
