import json
from collections import Counter, defaultdict
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import ZONE
from test_stage1_adaptive_execution import error, receipts
from test_stage1_semantic_v2 import MODELS, run, second
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import EXECUTION_V3, Checkpoints, Superseded
from semantica_agent.modules.documents.migrator import serialize_semantic_request
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.wire import EvidenceIndex, canonical_bytes

A, B, C, D = (f"p1_s{n}" for n in range(1, 5))
TEXT = "# Alpha\n# Beta\n# Gamma\n# Delta"


def mixed(env, blocker="FAIL_BLOCKING", *, reject=False, respond=None, text=TEXT, transform=None):
    client, _, gateway = env
    second(client)
    original = gateway.call_semantic_stage
    gateway.requests = []
    gateway.repair_bodies = []

    def call(*, stage, model, payload, **kwargs):
        gateway.requests.append((stage, model, payload))
        if stage == "repair":
            gateway.repair_bodies.append(
                serialize_semantic_request(
                    model=model,
                    payload=payload,
                    budget=kwargs["budget"],
                    system_prompt=kwargs["system_prompt"],
                    disable_thinking=kwargs["disable_thinking"],
                )
            )
        if respond and (answer := respond(stage, model, payload)) is not None:
            return answer
        if stage.startswith("repair"):
            answer = dict(
                patches=[
                    dict(
                        source_id=t["source_id"],
                        target_ids=[t["id"]],
                        replace_mentions=[
                            dict(
                                mention_id=t["writable_mentions"][0],
                                value=dict(
                                    lines=current["lines"],
                                    term="item",
                                    type="definition",
                                    claim="fixed " + t["source_id"],
                                ),
                            )
                        ],
                    )
                    for t in payload["targets"]
                    for current in payload["current"].get("mentions", [])
                    if current["id"] in t["writable_mentions"]
                ]
            )
        else:
            answer = original(stage=stage, model=model, payload=payload, **kwargs)
        if stage.startswith("audit"):
            for vote in answer["verdicts"]:
                key = vote["source_id"]
                if "repair" in stage:
                    if reject and model == MODELS[2] and key == B:
                        vote.update(verdict="FAIL_REPAIRABLE")
                elif (key, model) in ((B, MODELS[1]), (D, MODELS[2])):
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    )
                elif key == C and model == MODELS[1]:
                    vote.update(verdict=blocker)
        if transform:
            transform(stage, model, payload, answer)
        return answer

    gateway.call_semantic_stage = call
    return run(env, text)


def called(env, prefix):
    result = defaultdict(set)
    for stage, model, payload in env[2].requests:
        if stage.startswith(prefix):
            result[model].update(s["id"] for s in payload["sources"])
    return dict(result)


def test_blocking_source_does_not_veto_unrelated_repairs(env):
    task, audit = mixed(env)
    assert called(env, "repair") == {MODELS[0]: {B, D}}
    assert called(env, "audit_repair") == {m: {B, D} for m in MODELS[1:]}
    receipt = audit["semantic_audit"]
    assert receipt["repair"]["blocking_sources"] == [C]
    assert {m["start_line"] for m in audit["verified_mentions"]} == {1, 2, 4}
    assert [m["summary_claim"] for m in receipt["mentions_full"]] == [
        "# Alpha",
        "fixed " + B,
        "# Gamma",
        "fixed " + D,
    ]
    assert audit["final_status"] == task["stage"] == "verify_warning"
    assert task["candidate_manifest_sha256"] is None


def test_incomplete_source_does_not_veto_unrelated_repairs(env):
    _, audit = mixed(env, "INCOMPLETE")
    assert audit["semantic_audit"]["repair"]["touched_sources"] == [B, D]
    assert audit["semantic_audit"]["verifier_verdicts"]["verifier_1"][C]["verdict"] == "INCOMPLETE"


def test_physical_blocker_is_local_and_immutable(env):
    env[2].mode = "mapping"
    task, audit = mixed(env, "PASS")
    assert task["stage"] == "verify_warning"
    assert audit["candidates"][0]["physical_mapping_blocked"]
    assert audit["semantic_audit"]["repair"]["blocking_sources"] == [A]
    assert called(env, "repair") == {MODELS[0]: {B, D}}
    assert {m["start_line"] for m in audit["verified_mentions"]} == {2, 3, 4}


def test_blocked_source_survives_partial_merge(env):
    _, audit = mixed(env)
    receipt = audit["semantic_audit"]
    row = next(r for r in receipt["source_coverage"] if r["source_id"] == C)
    assert row["mention_ids"] == [receipt["mentions_full"][2]["mention_id"]]
    assert receipt["mentions_full"][2]["summary_claim"] == "# Gamma"
    assert C in receipt["defects_by_source"]


def test_accepted_source_remains_byte_identical(env):
    task, audit = mixed(env)
    lines = [
        dict(line_no=i, text=text, section_id="sec") for i, text in enumerate(TEXT.splitlines(), 1)
    ]
    final = audit["semantic_audit"]["mentions_full"][0]
    lines[0]["section_id"] = final["section_id"]
    spans = group_spans(Piece(lines[:1], []), 1)
    raw = next(r["answer"] for r in receipts(env) if r["stage"] == "extract")
    wire = Stage1ExtractWireV3(sources=raw["sources"][:1])
    original = materialize_extract_v3(
        wire, version_id=task["version_id"], spans=spans, evidence=EvidenceIndex(spans)
    )
    assert canonical_bytes(original.mentions[0].model_dump()) == canonical_bytes(final)


def claim(text, line=2):
    return dict(lines=[line, line], term="item", type="definition", claim=text)


def test_missing_obligation_creates_additive_patch(env):
    def transform(stage, model, payload, answer):
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1].update(
                dispositions=[dict(obligation_id="o1", disposition="MISSING")], defects=[]
            )
        if stage == "repair":
            target = payload["targets"][0]
            assert not target["writable_mentions"] and target["obligations"][0]["evidence"] == {
                "lines": [2, 2]
            }
            answer["patches"].append(
                dict(source_id=B, target_ids=[target["id"]], add_mentions=[claim("extra")])
            )

    _, audit = mixed(env, transform=transform)
    assert [m["summary_claim"] for m in audit["verified_mentions"] if m["start_line"] == 2] == [
        "# Beta",
        "extra",
    ]


def two_claims(stage, model, payload, answer):
    if stage == "extract":
        answer["sources"][1]["claims"].append(claim("untouched"))


def test_invalid_claim_replacement_is_target_local(env):
    _, audit = mixed(env, transform=two_claims)
    assert [m["summary_claim"] for m in audit["verified_mentions"] if m["start_line"] == 2] == [
        "fixed " + B,
        "untouched",
    ]
    request = next(p for s, _, p in env[2].requests if s == "repair")
    assert "untouched" not in str(request) and "# Alpha" not in str(request)


def test_removing_unsupported_claim_rebuilds_coverage(env):
    def transform(stage, model, payload, answer):
        two_claims(stage, model, payload, answer)
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]
        if stage == "repair":
            row = answer["patches"][0]
            row["remove_mentions"] = [row.pop("replace_mentions")[0]["mention_id"]]

    _, audit = mixed(env, transform=transform)
    receipt = audit["semantic_audit"]
    item = receipt["mentions_full"][1]
    assert item["summary_claim"] == "untouched"
    assert receipt["source_coverage"][1]["mention_ids"] == [item["mention_id"]]


def test_patch_cannot_remove_frozen_claim(env):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].update(source_id=A, remove_mentions=["m1"])

    _, audit = mixed(env, transform=transform)
    assert audit["semantic_audit"]["repair"]["touched_sources"] == []
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"]
    ] == TEXT.splitlines()


@pytest.mark.parametrize(
    "invalid", ["foreign", "unknown", "omitted", "duplicate", "conflict", "context", "coverage"]
)
def test_patch_cannot_reference_other_source(env, invalid):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            row = answer["patches"][0]
            if invalid == "foreign":
                row["remove_mentions"] = ["m2"]
            if invalid == "unknown":
                row["target_ids"] = ["t99"]
            if invalid == "omitted":
                answer["patches"].pop()
            if invalid == "duplicate":
                row["target_ids"] *= 2
            if invalid == "conflict":
                row["remove_mentions"] = ["m1"]
            if invalid == "context":
                row["add_mentions"] = [claim("foreign", 1)]
            if invalid == "coverage":
                row.pop("replace_mentions")
                row["remove_mentions"] = ["m1"]

    _, audit = mixed(env, transform=transform)
    assert audit["semantic_audit"]["repair"]["unresolved_targets"]
    assert not called(env, "audit_repair")


def test_shared_claim_targets_form_one_component(env):
    def transform(stage, model, payload, answer):
        if stage == "audit_w1":
            answer["verdicts"][1].update(
                verdict="FAIL_REPAIRABLE",
                defects=[
                    dict(code="CONDITION_OMISSION", obligation_id="o1"),
                    dict(code="SCOPE_DRIFT", claim_id="m1", evidence=dict(lines=[2, 2])),
                ],
            )
        if stage == "repair":
            answer["patches"][0]["target_ids"] += answer["patches"].pop(1)["target_ids"]

    _, audit = mixed(env, transform=transform)
    assert audit["semantic_audit"]["repair"]["successful_components"] == 2
    req = next(p for s, _, p in env[2].requests if s == "repair")
    assert [o["id"] for o in req["targets"][0]["obligations"]] == ["v1_o1", "v2_o1"]
    assert req["targets"][0]["writable_mentions"] == req["targets"][1]["writable_mentions"]


def split(stage, model, payload):
    if stage == "repair" and not payload["execution"]["path"]:
        error(stage)


def test_independent_patch_failure_preserves_successful_sibling(env):
    def fail(stage, model, payload):
        split(stage, model, payload)
        if stage == "repair" and payload["execution"]["path"] == "L":
            return dict(patches=[])

    _, audit = mixed(env, respond=fail)
    receipt = audit["semantic_audit"]
    assert receipt["repair"]["successful_components"] == 1
    assert receipt["repair"]["touched_sources"] == [D]
    assert receipt["mentions_full"][1]["summary_claim"] == "# Beta"
    assert B in receipt["defects_by_source"]


def test_reaudit_uses_original_blind_inventory(env):
    mixed(env)
    assert Counter(m for s, m, p in env[2].requests if s.startswith("inventory")) == Counter(
        MODELS[1:]
    )
    for model in MODELS[1:]:
        for key in (B, D):
            rows = [
                row["own_inventory"]
                for s, m, p in env[2].requests
                if s.startswith("audit") and m == model
                for row in p["sources"]
                if row["id"] == key
            ]
            assert len(rows) == 2 and rows[0] == rows[1]


def test_both_verifiers_reaudit_every_touched_source(env):
    _, audit = mixed(env, respond=split)
    assert called(env, "audit_repair") == {m: {B, D} for m in MODELS[1:]}
    assert audit["semantic_audit"]["repair"]["verification_rounds"] == 2


def test_untouched_source_votes_are_reused(env):
    _, audit = mixed(env)
    receipt = audit["semantic_audit"]
    for role, rows in receipt["round0_verifier_verdicts"].items():
        for key in (A, C):
            assert rows[key] == receipt["verifier_verdicts"][role][key]
    assert all(not {A, C} & keys for keys in called(env, "audit_repair").values())


def question(stage, model, payload, answer):
    if stage == "extract":
        answer["questions"] = [
            dict(
                category="condition",
                question="Which applies?",
                impact="Ambiguous",
                left_line=2,
                right_line=3,
            )
        ]
    if stage == "audit_w1" and model == MODELS[1]:
        answer["verdicts"][1]["defects"] = []
    if stage == "repair":
        answer["patches"][0]["remove_questions"] = ["q1"]


def test_modified_question_reaudits_both_owners(env):
    _, audit = mixed(env, "PASS", transform=question)
    assert called(env, "audit_repair") == {m: {B, C, D} for m in MODELS[1:]}
    assert not audit["business_questions"] and audit["final_status"] == "migrating"


def test_repair_cannot_override_existing_blocking_vote(env):
    task, audit = mixed(env, transform=question)
    assert C in called(env, "audit_repair")[MODELS[1]]
    assert (
        audit["semantic_audit"]["verifier_verdicts"]["verifier_1"][C]["verdict"] == "FAIL_BLOCKING"
    )
    assert task["stage"] == "verify_warning"


def test_second_verifier_rejects_repair(env):
    task, audit = mixed(env, "PASS", reject=True)
    assert task["stage"] == "verify_warning"
    assert set(audit["semantic_audit"]["defects_by_source"]) == {B}


def test_failed_reaudit_never_triggers_second_repair_round(env):
    _, audit = mixed(env, reject=True)
    assert len([s for s, _, _ in env[2].requests if s.startswith("repair")]) == 1
    assert audit["semantic_audit"]["repair_round"] == 1


def test_split_repair_children_share_original_round(env):
    mixed(env, respond=split)
    nodes = [r for r in receipts(env) if r["stage"] == "repair"]
    assert [r["path"] for r in nodes] == ["", "L", "R"]
    for field in (
        "original_result_digest",
        "target_digest",
        "inventory_digest",
        "initial_vote_digest",
        "dependency_digest",
    ):
        assert len({r[field] for r in nodes}) == 1 and len(nodes[0][field]) == 64
    assert all(
        r["repair_round"] == 1 and r["patch_protocol"] == "obligation-patch-v1" for r in nodes
    )


def test_restart_after_first_patch_success(env, monkeypatch):
    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kw):
        node = kw["node_call"].node
        if node.stage_family == "repair" and node.path == "R":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", interrupt)
        task, _ = mixed(env, "PASS", respond=split)
    task = env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/run").json()["data"]
    assert task["stage"] == "staged_candidate"
    assert [p["execution"]["path"] for s, _, p in env[2].requests if s == "repair"] == [
        "",
        "L",
        "R",
    ]


def test_noop_repair_keeps_original_defects(env):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            for row in answer["patches"]:
                row.pop("replace_mentions")

    _, audit = mixed(env, "PASS", transform=transform)
    assert not called(env, "audit_repair")
    assert set(audit["semantic_audit"]["defects_by_source"]) == {B, D}
    assert audit["semantic_audit"]["repair"]["successful_components"] == 0


def test_remaining_blocker_prevents_staging(env):
    task, audit = mixed(env, "INCOMPLETE", respond=split)
    assert audit["semantic_audit"]["repair"]["successful_components"] == 2
    assert task["candidate_manifest_sha256"] is None and task["stage"] == "verify_warning"


def test_cross_piece_audit_uses_final_repaired_claims(env):
    env[1].zone_a_max_batch_bytes = 1024
    mixed(env, "PASS", text=TEXT + "\n# " + ("more " * 250))
    requests = [p for s, m, p in env[2].requests if s.startswith("cross_piece_audit")]
    assert requests and all("fixed " + B in str(p) for p in requests)


def test_full_repair_preserves_business_question_redaction(env):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].update(
                add_candidates=[
                    dict(term="item", summary="item", lines=[2, 2], proposed_column="private_value")
                ],
                add_questions=[
                    dict(
                        category="condition",
                        question="Which applies?",
                        impact="private_value",
                        left_line=2,
                        right_line=4,
                    )
                ],
            )

    task, audit = mixed(env, "PASS", transform=transform)
    assert not audit["business_questions"] and task["stage"] == "verify_warning"
    assert "private_value" not in str((audit, receipts(env), task))
    assert B in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert audit["candidates"][0]["physical_mapping_blocked"]


def test_later_repair_redacts_earlier_patch_and_verifier_input(env):
    def transform(stage, model, payload, answer):
        if stage != "repair":
            return
        patch = answer["patches"][0]
        if patch["source_id"] == B:
            patch["replace_mentions"][0]["value"]["claim"] = "forbidden_field"
        else:
            patch["add_candidates"] = [
                dict(term="item", summary="new", lines=[4, 4], proposed_predicate="forbidden_field")
            ]

    task, audit = mixed(env, "PASS", respond=split, transform=transform)
    assert task["stage"] == "verify_warning"
    assert audit["semantic_audit"]["repair"]["blocking_sources"] == [B, D]
    assert all(m["start_line"] not in (2, 4) for m in audit["verified_mentions"])
    reaudits = [p for s, m, p in env[2].requests if s.startswith("audit_repair")]
    assert reaudits and "forbidden_field" not in str((reaudits, receipts(env), task, audit))


def test_candidate_replacement_is_reaudited_without_changing_claim(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["candidates"] = [
                dict(term="item", summary="original", lines=[2, 2])
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = []
        if stage == "repair":
            patch = answer["patches"][0]
            patch.pop("replace_mentions")
            patch["replace_candidates"] = [
                dict(candidate_id="c1", value=dict(term="item", summary="updated", lines=[2, 2]))
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "staged_candidate"
    assert audit["candidates"][0]["summary"] == "updated"
    assert audit["semantic_audit"]["mentions_full"][1]["summary_claim"] == "# Beta"
    assert called(env, "audit_repair") == {m: {B, D} for m in MODELS[1:]}


def test_frozen_replacement_plan_replays_original_decoder(env, monkeypatch):
    from test_stage1_semantic_v2 import upload

    client, _, gateway = env
    gateway.mode = "repair"
    url = upload(client, TEXT) + "/run"

    def stop(*args, **kwargs):
        raise Superseded

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        patch.setattr(Checkpoints, "invoke_call", stop)
        client.post(url)
    assert EXECUTION_V3["repair"] == "obligation-patch-v1"
    assert client.post(url).json()["data"]["stage"] == "staged_candidate"
    repair = next(p for s, _, p in gateway.calls if s == "repair")
    assert "targets" not in repair and "claims" in repair["sources"][0]


def test_atomic_component_cannot_split_shared_claim(env):
    def transform(stage, model, payload, answer):
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="CONDITION_OMISSION", obligation_id="o1"),
                dict(code="SCOPE_DRIFT", claim_id="m1", evidence=dict(lines=[2, 2])),
            ]

    task, audit = mixed(
        env, "PASS", respond=split, text="# Alpha\n# Beta\nmore", transform=transform
    )
    repair = audit["semantic_audit"]["repair"]
    repairs = [p for s, _, p in env[2].requests if s == "repair"]
    assert task["stage"] == "verify_warning"
    assert repair["component_count"] == 1 and len(repair["unresolved_targets"]) == 2
    assert len(repairs) == 1 and len(repairs[0]["targets"]) == 2
    assert [p["execution"]["path"] for p in repairs] == [""]


def test_repair_budget_remains_global(env):
    env[1].stage1_max_repair_calls_per_piece = 1
    task, audit = mixed(env, respond=split)
    assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED" and audit is None


def test_unknown_patch_result_stops_for_reconciliation(env):
    def unknown(stage, model, payload):
        if stage == "repair":
            raise TimeoutError

    task, audit = mixed(env, respond=unknown)
    assert task["outstanding_call_id"] and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    assert audit is None and not called(env, "audit_repair")
    marker = next(r for r in receipts(env) if r["stage"] == "repair")
    assert not {
        "_blocked_sources",
        "_restriction_sha256",
        "_redaction_mode",
        "_redaction_tokens",
    }.intersection(marker)


def test_resolution_only_clears_targeted_unresolved_items():
    from semantica_agent.modules.documents.semantic_extraction import Stage1UnresolvedItem

    spans = group_spans(Piece([dict(line_no=1, section_id="sec", text="source")], []), 1)
    wire = Stage1ExtractWireV3(
        sources=[dict(source_id=A, claims=[claim("source", 1)], unresolved_reason="first")]
    )
    original = materialize_extract_v3(
        wire, version_id="v", spans=spans, evidence=EvidenceIndex(spans)
    )
    original.unresolved_items.append(Stage1UnresolvedItem(source_id=A, reason="second"))
    first, second = original.unresolved_index()
    updated = original.model_copy(deep=True)
    updated.rebuild_coverage(spans[0], "EXTRACTED", None, {first})
    assert list(updated.unresolved_index()) == [second]
    assert updated.source_coverage[0].disposition == "UNRESOLVED"
    assert len(original.unresolved_items) == 2
    updated.validate_sources(spans)


def test_resolution_cannot_credit_unrelated_unsupported_claim():
    from semantica_agent.modules.documents import semantic_repair as repair

    spans = group_spans(
        Piece(
            [
                dict(line_no=n, section_id="sec", text=text)
                for n, text in enumerate(("one", "two"), 1)
            ],
            [],
        ),
        1,
    )
    index = EvidenceIndex(spans)
    original = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=A,
                    claims=[claim("one", 1), claim("wrong", 2)],
                    unresolved_reason="check",
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    (uid,) = original.unresolved_index()
    base = repair.digest(original.model_dump())
    first, second = original.mentions
    targets = (
        repair.RepairTarget(
            "u",
            A,
            ("UNRESOLVED_REFERENCE",),
            (),
            (),
            (),
            (),
            (repair.resolved(spans[0], first),),
            (),
            base,
            (uid,),
        ),
        repair.RepairTarget(
            "m",
            A,
            ("UNSUPPORTED_CLAIM",),
            (),
            (second.mention_id,),
            (),
            (),
            (repair.resolved(spans[0], second),),
            (),
            base,
        ),
    )
    plan = repair.RepairPlan(1, 1, base, frozenset(), frozenset([A]), targets, base, base, base)
    components = repair.repair_components(plan, original, index)
    assert len(components) == 2
    _, decode = repair.repair_request(components, original, index)
    batch = decode(
        dict(
            patches=[
                dict(source_id=A, target_ids=[alias], resolution="EXTRACTED")
                for alias in ("t1", "t2")
            ]
        ),
        True,
    )
    merged = repair.apply_valid_patches(
        original=original, patches=[batch], plan=plan, spans=spans, version_id="v", strict=True
    )
    assert not merged.extraction.unresolved_items
    assert merged.unresolved_target_ids == {"m"}


def generated_payload(env, task):
    with Session(env[0].app.state.engine) as db:
        return json.loads(db.get(ZoneAMigrationTask, task["task_id"]).generated_payload_json)


def hidden_candidate(line):
    return dict(term="item", summary="item", lines=[line, line], proposed_column="hiddenmark")


def warehouse_project(env):
    from semantica_agent.modules.projects.models import Project

    with Session(env[0].app.state.engine) as db:
        db.get(Project, "proj_kb").project_type = "warehouse"
        db.commit()


@pytest.mark.parametrize(
    "scenario", ["knowledge", "warehouse", "malformed", "clean", "warehouse_clean"]
)
@pytest.mark.parametrize("restart", [False, True])
def test_rejected_retry_question_is_blocked(env, monkeypatch, restart, scenario):
    if scenario.startswith("warehouse"):
        warehouse_project(env)
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "extract" and scenario.startswith("warehouse"):
            answer["sources"][0]["candidates"] = [
                dict(hidden_candidate(1), proposed_column="Alpha")
            ]
        if stage != "repair":
            return
        attempts += 1
        patch = answer["patches"][0]
        if attempts == 1:
            if scenario == "malformed":
                patch.update(add_candidates=hidden_candidate(2))
            else:
                patch.update(target_ids=["t99"], add_candidates=[hidden_candidate(2)])
        elif not scenario.endswith("clean"):
            patch["add_questions"] = [
                dict(
                    category="condition",
                    question="Which applies?",
                    impact="hiddenmark",
                    left_line=2,
                    right_line=4,
                )
            ]

    retry = Checkpoints._retry_node

    def interrupt(*args, **kwargs):
        if retry(*args, **kwargs):
            raise Superseded
        return False

    with monkeypatch.context() as patch:
        if restart:
            patch.setattr(Checkpoints, "_retry_node", interrupt)
        task, audit = mixed(env, "PASS", transform=transform)
    if restart:
        assert audit is None and attempts == 1
        task, audit = resume(env, task)
    assert attempts == 2
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    reaudits = [p for s, _, p in env[2].requests if s.startswith("audit_repair")]
    assert reaudits and "hiddenmark" not in str(reaudits)
    if scenario.startswith("warehouse"):
        assert audit["candidates"][0]["proposed_column"] == "Alpha"
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))
    assert not audit["business_questions"] and audit["final_status"] == "verify_warning"
    assert B in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert next(r for r in receipts(env) if r["kind"] == "validation_retry")["_redaction_tokens"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("discovery", ["L", "R"])
def test_split_restrictions_preserve_replay_and_protect_next_request(
    env, monkeypatch, restart, discovery
):
    rejected = False

    def transform(stage, model, payload, answer):
        nonlocal rejected
        if stage == "extract":
            index = 1 if discovery == "R" else 3
            answer["sources"][index]["claims"] = [claim("hiddenmark", index + 1)]
        if stage == "repair":
            path = payload["execution"]["path"]
            row = answer["patches"][0]
            if path == discovery and not rejected:
                rejected = True
                row.update(
                    target_ids=["t99"], add_candidates=[hidden_candidate(2 if path == "L" else 4)]
                )
            elif path == "L" and discovery == "R":
                row["replace_mentions"][0]["value"] = claim("hiddenmark")

    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kw):
        node = kw["node_call"].node
        if (discovery == "L" and node.stage_family == "repair" and node.path == "R") or (
            discovery == "R" and args[1].startswith("audit_repair")
        ):
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        if restart:
            patch.setattr(Checkpoints, "invoke_call", interrupt)
        task, audit = mixed(env, "PASS", respond=split, transform=transform)
    if restart:
        assert audit is None
        if discovery == "R":
            assert "hiddenmark" in str(
                next(r for r in receipts(env) if r["stage"] == "repair" and r["path"] == "L")
            )
        task, audit = resume(env, task)
    if discovery == "R":
        repair = audit["semantic_audit"]["repair"]
        assert repair["successful_components"] == len(repair["unresolved_targets"]) == 1
    else:
        right = [
            p for s, _, p in env[2].requests if s == "repair" and p["execution"]["path"] == "R"
        ]
        assert len(right) == 1 and "hiddenmark" not in str(right)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))


@pytest.mark.parametrize("warehouse", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("first_record", ["claim", "candidate"])
def test_late_rejection_invalidates_quorum_and_protects_later_audit(
    env, monkeypatch, warehouse, restart, first_record
):
    if warehouse:
        warehouse_project(env)
    env[1].zone_a_max_batch_bytes = 256
    text = "\n".join("# " + c * 180 for c in "abc")
    rejected = False

    def transform(stage, model, payload, answer):
        nonlocal rejected
        if stage == "extract":
            row = answer["sources"][0]
            if row["source_id"] == A and first_record == "candidate":
                row["candidates"] = [dict(term="item", summary="hiddenmark", lines=[1, 1])]
            elif row["source_id"] != "p2_s1":
                row["claims"][0]["claim"] = "hiddenmark"
        if stage == "audit_w1" and answer["verdicts"][0]["source_id"] == "p2_s1":
            answer["verdicts"][0].update(
                verdict="FAIL_REPAIRABLE", defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]
            )
        if stage == "repair" and not rejected:
            rejected = True
            answer["patches"][0].update(target_ids=["t99"], add_candidates=[hidden_candidate(2)])

    with monkeypatch.context() as patch:
        if restart:
            stop_before(patch, "cross_piece_audit")
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    if restart:
        assert audit is None
        task, audit = resume(env, task)
    later = [
        p for s, _, p in env[2].requests if s == "audit_w1" and p["sources"][0]["id"] == "p3_s1"
    ]
    cross = [p for s, _, p in env[2].requests if s.startswith("cross_piece_audit")]
    assert len(later) == 2 and cross and "hiddenmark" not in str((later, cross))
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert all(m["start_line"] != 1 for m in audit["verified_mentions"])
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))


@pytest.mark.parametrize("marker", ["split", "terminal"])
def test_invalid_repair_retains_tokens_on_last_attempt(env, monkeypatch, marker):
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "repair" and not payload["execution"]["path"]:
            attempts += 1
            answer["patches"].insert(0, None)
            if attempts == 2:
                answer["patches"][1]["replace_candidates"] = [
                    dict(candidate_id="c99", value=hidden_candidate(2))
                ]
                answer["_redaction_tokens"] = ["forged"]

    failure = Checkpoints._failure

    def interrupt(*args, **kwargs):
        failure(*args, **kwargs)
        raise Superseded

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_failure", interrupt)
        task, audit = mixed(
            env, "PASS", text=TEXT if marker == "split" else "# Alpha\n# Beta", transform=transform
        )
    assert attempts == 2 and audit is None
    last = receipts(env)[-1]
    assert last["kind"] == marker and last["_redaction_tokens"]
    assert "hiddenmark" not in str(last) and "forged" not in str(last)
    task, audit = resume(env, task)
    assert audit and attempts == 2
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))


def test_invalid_extract_harvests_mapping_before_schema_validation(env):
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "extract":
            attempts += 1
            if attempts == 1:
                answer["sources"][0]["candidates"] = [None, hidden_candidate(1)]
            else:
                answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"

    task, audit = mixed(env, "PASS", transform=transform)
    assert attempts == 2 and audit["verified_mentions"]
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))


@pytest.mark.parametrize("code", ["MIGRATION_BUDGET_EXHAUSTED", "MODEL_USAGE_OVERRUN"])
def test_terminal_budget_failure_scrubs_successful_receipts(env, code):
    if code == "MIGRATION_BUDGET_EXHAUSTED":
        env[1].stage1_max_repair_calls_per_piece = 1

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "repair":
            row = answer["patches"][0]
            row["add_candidates"] = [hidden_candidate(2)]
            if code == "MIGRATION_BUDGET_EXHAUSTED":
                row["target_ids"] = ["t99"]
        if stage.startswith("audit_repair"):
            error(stage, code)

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["error_code"] == code and audit is None
    assert "hiddenmark" not in str(receipts(env))


@pytest.mark.parametrize("cross_piece", [False, True])
def test_late_mapping_scrubs_document_after_replay(env, monkeypatch, cross_piece):
    env[1].zone_a_max_batch_bytes = 256
    text = "# " + "a" * 180 + "\n# " + "b" * 180 if cross_piece else "# Alpha\n# Beta"
    target = "p2_s1" if cross_piece else B
    prefix = "cross_piece_audit" if cross_piece else "audit_repair"

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "audit_w1":
            for row in answer["verdicts"]:
                if row["source_id"] == target:
                    row.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(code="UNSUPPORTED_CLAIM", claim_id="m1", detail="hiddenmark")
                        ],
                    )
                else:
                    row["repair_hints"] = ["hiddenmark"]
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(2)]

    with monkeypatch.context() as patch:
        stop_before(patch, prefix)
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert audit is None
    for stage in ("extract", "audit_w1"):
        assert any("hiddenmark" in str(r) for r in receipts(env) if r["stage"] == stage)
    task, audit = resume(env, task)
    assert task["stage"] == "verify_warning", task
    requests = [p for s, _, p in env[2].requests if s.startswith(prefix)]
    assert requests and "hiddenmark" not in str(requests)
    if not cross_piece:
        assert A in audit["semantic_audit"]["repair"]["reaudited_sources"]
    assert audit["semantic_audit"]["round0_verifier_verdicts"]
    assert "hiddenmark" not in str((task, audit, receipts(env), generated_payload(env, task)))
    assert not audit["verified_mentions"]
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert A in audit["semantic_audit"]["repair"]["reaudited_sources"]
    if cross_piece:
        assert A in audit["semantic_audit"]["repair"]["touched_sources"]
        assert all(A in called(env, "audit_repair")[m] for m in MODELS[1:])


TWO_LINES = "# Alpha\n# Beta\nmore\n# Gamma"


@pytest.mark.parametrize("operation", ["resolution", "readd", "unrelated", "identical"])
def test_independent_noop_cannot_use_sibling_change(env, operation):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong"), claim("still wrong", 3)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2")
            ]
        if stage == "repair":
            patch = next(
                (
                    p
                    for p in answer["patches"]
                    if p["replace_mentions"][0]["value"]["lines"] == [3, 3]
                ),
                None,
            )
            if patch is None:
                return
            if operation == "identical":
                patch["replace_mentions"][0]["value"] = claim("still wrong", 3)
            else:
                alias = patch.pop("replace_mentions")[0]["mention_id"]
                if operation == "resolution":
                    patch["resolution"] = "EXTRACTED"
                elif operation == "readd":
                    patch.update(remove_mentions=[alias], add_mentions=[claim("still wrong", 3)])
                else:
                    patch["add_mentions"] = [claim("unrelated", 2)]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert repair["component_count"] == 2
    assert repair["successful_components"] == len(repair["unresolved_targets"]) == 1
    mentions = audit["semantic_audit"]["mentions_full"]
    assert [m["summary_claim"] for m in mentions] == [
        "# Alpha",
        "fixed " + B,
        "still wrong",
        "# Gamma",
    ]
    assert "unrelated" not in [m["summary_claim"] for m in mentions]
    assert audit["final_status"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    final_ids = {m["mention_id"] for m in mentions}
    for defects in audit["semantic_audit"]["defects_by_source"].values():
        for d in defects:
            if d.get("claim_id") is not None:
                assert d["claim_id"] in final_ids


@pytest.mark.parametrize("operation", ["cancel", "noop", "merged"])
def test_same_line_disputes_require_independent_changes(env, operation):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong"), claim("still wrong")]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2")
            ]
        if stage == "repair":
            by_claim = {m["id"]: m["claim"] for m in payload["current"]["mentions"]}
            rows = {by_claim[p["replace_mentions"][0]["mention_id"]]: p for p in answer["patches"]}
            first, second = rows["wrong"], rows["still wrong"]
            alias = second.pop("replace_mentions")[0]["mention_id"]
            if operation == "cancel":
                first["add_mentions"] = [claim("still wrong")]
                second["remove_mentions"] = [alias]
            elif operation == "merged":
                first["target_ids"].extend(second["target_ids"])
                answer["patches"] = [first]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert repair["component_count"] == 1
    assert len(repair["unresolved_targets"]) == 2
    assert repair["successful_components"] == 0
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert not called(env, "audit_repair")
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong", "still wrong"]


@pytest.mark.parametrize("operation", ["copy", "swap", "move", "split_swap"])
def test_sibling_cancellation_keeps_disputed_claims(env, operation):
    line = 2 if operation.endswith("swap") else 3

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong"), claim("still wrong", line)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2")
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                replacement = patch["replace_mentions"][0]
                first = (
                    next(
                        m["claim"]
                        for m in payload["current"]["mentions"]
                        if m["id"] == replacement["mention_id"]
                    )
                    == "wrong"
                )
                if operation == "copy":
                    if first:
                        patch["add_mentions"] = [claim("still wrong", 3)]
                    else:
                        patch.pop("replace_mentions")
                        patch["remove_mentions"] = [replacement["mention_id"]]
                else:
                    replacement["value"] = claim("still wrong", line) if first else claim("wrong")

    task, audit = mixed(
        env,
        "PASS",
        text=TWO_LINES,
        transform=transform,
        respond=split if operation == "split_swap" else None,
    )
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    repair = audit["semantic_audit"]["repair"]
    assert repair["unresolved_targets"]
    claims = [m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"]]
    if operation == "copy":
        assert "wrong" in claims and "still wrong" not in claims
    else:
        assert repair["successful_components"] == 0
        assert claims[1:3] == ["wrong", "still wrong"]


@pytest.mark.parametrize("source_item", [True, False, "mismatch"])
@pytest.mark.parametrize("remove", [True, False])
def test_unresolved_reference_preserves_unrelated_question(env, remove, source_item):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            row = answer["sources"][1]
            row["claims"] = [claim("wrong")]
            if source_item == "mismatch":
                row["claims"] = [claim("wrong", 3)]
            elif source_item:
                row["unresolved_reason"] = "check"
            else:
                row["claims"][0]["unresolved"] = ["x"]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which applies?",
                    impact="Ambiguous",
                    left_line=3,
                    right_line=4,
                )
            ]
        if stage == "audit_w1":
            answer["verdicts"][1].update(verdict="PASS", defects=[])
            if source_item == "mismatch" and model == MODELS[1]:
                answer["verdicts"][1].update(
                    verdict="FAIL_REPAIRABLE",
                    defects=[dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[2, 2]))],
                )
        if stage == "repair":
            patch = answer["patches"][0]
            if source_item is True:
                patch["resolution"] = "EXTRACTED"
            if remove:
                patch["remove_questions"] = ["q1"]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    request = next(p for s, _, p in env[2].requests if s == "repair")
    assert not request["targets"][0]["writable_questions"]
    assert bool(audit["semantic_audit"]["repair"]["unresolved_targets"]) == remove
    assert generated_payload(env, task)["business_questions"][0]["question"] == "Which applies?"
    if not remove:
        assert audit["business_questions"][0]["question"] == "Which applies?"
        assert task["requires_human_review"] is True


@pytest.mark.parametrize("line", [2, 3])
def test_evidence_only_resolves_claim_or_bounds_fallback(env, line):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong")]
            if line == 2:
                answer["sources"][1]["claims"].append(claim("unrelated", 3))
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", evidence=dict(lines=[line, line]))
            ]

    task, _ = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    request = next(p for s, _, p in env[2].requests if s == "repair")
    assert request["targets"][0]["writable_mentions"] == ["m1"]
    assert [m["claim"] for m in request["current"]["mentions"]] == ["wrong"]
    assert task["stage"] == "staged_candidate"


@pytest.mark.parametrize("line", [2, 3])
def test_missing_defect_keeps_standalone_evidence(env, line):
    def transform(stage, model, payload, answer):
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="MISSING_OBLIGATION", evidence=dict(lines=[line, line]))
            ]
        if stage == "repair":
            answer["patches"] = [
                dict(source_id=B, target_ids=["t1"], add_mentions=[claim("added", line)])
            ]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    target = next(p["targets"][0] for s, _, p in env[2].requests if s == "repair")
    assert target["obligations"] == [] and target["evidence"] == [{"lines": [line, line]}]
    assert task["stage"] == "staged_candidate"


def test_deterministic_missing_literal_cannot_replace_bound_claim(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("more", 3)]
        if stage.startswith("inventory"):
            answer["inventories"][1]["obligations"][0].update(evidence=dict(lines=[2, 2]))
        if stage == "audit_w1":
            answer["verdicts"][1].update(verdict="PASS", defects=[])
        if stage == "repair":
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=["t1"],
                    replace_mentions=[dict(mention_id="m1", value=claim("100"))],
                )
            ]

    task, audit = mixed(
        env, "PASS", text=TWO_LINES.replace("Beta", "Beta 100"), transform=transform
    )
    target = next(p["targets"][0] for s, _, p in env[2].requests if s == "repair")
    assert target["codes"] == ["MISSING_OBLIGATION"] and not target["writable_mentions"]
    assert (
        audit["semantic_audit"]["repair"]["unresolved_targets"]
        and task["stage"] == "verify_warning"
    )
    assert audit["semantic_audit"]["mentions_full"][1]["summary_claim"] == "more"


def stop_before(monkeypatch, prefix):
    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kw):
        if args[1].startswith(prefix):
            raise Superseded
        return invoke(self, *args, **kw)

    monkeypatch.setattr(Checkpoints, "invoke_call", interrupt)


def resume(env, task):
    client = env[0]
    task = client.post(ZONE + "/migration-tasks/" + task["task_id"] + "/run").json()["data"]
    with Session(client.app.state.engine) as db:
        raw = db.get(ZoneAMigrationTask, task["task_id"]).verification_payload_json
    return task, json.loads(raw) if raw else None


@pytest.mark.parametrize(
    "tamper",
    [
        dict(repair_round=True),
        dict(repair_round=1.0),
        dict(batch=True),
        dict(task_attempt=0),
        dict(task_attempt=-1),
        dict(batch=-1),
        dict(_blocked_sources=[B]),
        dict(_blocked_sources=[False]),
        dict(_redaction_tokens=[]),
        *[
            dict(_redaction_tokens=[["a" * 16, [[kind, length, digest]]]])
            for kind, length, digest in [
                (False, 1, "b" * 32),
                (1, 1.0, "b" * 32),
                (-1, 0, "b" * 32),
                (-1, -1, "b" * 32),
                (-2, 1, "b" * 32),
                (2, 1, "b" * 32),
                (1, 1, "g" * 32),
                (1, 1, ""),
            ]
        ],
        dict(_redaction_tokens=[["x" * 16, [[1, 1, "b" * 32]]]]),
    ],
)
def test_saved_repair_rejects_invalid_metadata(env, monkeypatch, tamper):
    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS")
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="succeeded")
        ).one()
        row.response_json = json.dumps(dict(json.loads(row.response_json), **tamper))
        db.commit()
    task, _ = resume(env, task)
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize("stage", ["extract", "repair"])
@pytest.mark.parametrize(
    "bad", [{}, [], None, [[0, 0, ["column", "column"]]], [[0, 0, []]], [[0, -1, ["column"]]]]
)
def test_saved_mapping_metadata_must_match_candidates(env, monkeypatch, stage, bad):
    def transform(label, model, payload, answer):
        if label == stage:
            if stage == "repair":
                answer["patches"][0]["add_candidates"] = [hidden_candidate(2)]
            else:
                answer["sources"][0]["candidates"] = [hidden_candidate(1)]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage=stage, state="succeeded")).one()
        data = json.loads(row.response_json)
        answer = data["answer"]
        assert answer["_redaction_tokens"] and answer.pop("_blocked_mappings")
        if bad is not None:
            answer["_blocked_mappings"] = (
                [[A if stage == "extract" else i, j, n] for i, j, n in bad] if bad else bad
            )
        row.response_json = json.dumps(data)
        db.commit()
    task, _ = resume(env, task)
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize("index,value", [(1, 0), (1, -1), (0, -2), (0, 1), (2, "g" * 32)])
def test_retry_rejects_corrupt_restriction_before_call(env, monkeypatch, index, value):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].update(target_ids=["t99"], add_candidates=[hidden_candidate(2)])

    retry = Checkpoints._retry_node

    def interrupt(*args, **kwargs):
        assert retry(*args, **kwargs)
        raise Superseded

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", interrupt)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        marker = json.loads(row.response_json)
        assert marker["kind"] == "validation_retry" and marker["_blocked_sources"] == [B]
        marker["_redaction_tokens"][0][1][0][index] = value
        row.response_json = json.dumps(marker)
        db.commit()
    task, _ = resume(env, task)
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert sum(stage == "repair" for stage, _, _ in env[2].requests) == 1


@pytest.mark.parametrize(
    "value,match,miss",
    [
        ("x1", "x1", "x1kg"),
        ("col_1", "t.col_1", "col_10"),
        ("1", "1kg", "1.25"),
        ("-1.5", "-1.5kg", "-1.50"),
        ("a.b", "a.b", "a.bc"),
        ("status = 1", "status = 1", "status = 10"),
    ],
)
def test_restriction_boundaries_survive_serialization(value, match, miss):
    from semantica_agent.modules.documents.semantic_extraction import disclosed, redaction_tokens

    tokens = json.loads(json.dumps([redaction_tokens("a" * 16, {value})]))
    for private, saved in (({value}, ()), ((), tokens)):
        assert disclosed(match, private, tokens=saved)
        assert not disclosed(miss, private, tokens=saved)


def stop_after_retry(monkeypatch):
    retry = Checkpoints._retry_node

    def interrupt(*args, **kwargs):
        if retry(*args, **kwargs):
            raise Superseded
        return False

    monkeypatch.setattr(Checkpoints, "_retry_node", interrupt)


@pytest.mark.parametrize("restart", [None, "retry", "reaudit"])
@pytest.mark.parametrize("warehouse", [False, True])
def test_retry_rebuilds_request_and_preserves_identifier_boundaries(
    env, monkeypatch, restart, warehouse
):
    if warehouse:
        warehouse_project(env)
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = "x1kg"
            answer["sources"][1]["claims"][0]["claim"] = "hiddenmark"
        if stage.startswith("inventory"):
            for row in answer["inventories"]:
                row["obligations"][0]["applies_to"] = "hiddenmark"
        if stage == "repair":
            attempts += 1
            if attempts == 1:
                answer["patches"][0].update(
                    target_ids=["t99"],
                    add_candidates=[
                        hidden_candidate(2),
                        dict(hidden_candidate(2), proposed_column="x1"),
                    ],
                )

    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kwargs):
        result = invoke(self, *args, **kwargs)
        if args[1].startswith("audit_repair"):
            raise Superseded
        return result

    with monkeypatch.context() as patch:
        if restart == "retry":
            stop_after_retry(patch)
        if restart == "reaudit":
            patch.setattr(Checkpoints, "invoke_call", interrupt)
        task, audit = mixed(env, "PASS", transform=transform)
    if restart:
        assert audit is None
        task, audit = resume(env, task)
    assert task["stage"] == "verify_warning", task
    assert audit["verified_mentions"][0]["summary_claim"] == "x1kg"
    first, second_request = [p for s, _, p in env[2].requests if s == "repair"]
    assert "hiddenmark" in str(first["current"]) and "hiddenmark" not in str(second_request)
    first_row, second_row = [r for r in receipts(env) if r["stage"] == "repair"]
    assert first_row["node_digest"] == second_row["node_digest"]
    assert first_row["request_sha256"] != second_row["request_sha256"]
    for body, row in zip(env[2].repair_bodies, (first_row, second_row), strict=True):
        assert row["request_sha256"] == sha256(body).hexdigest()
        assert row["accounting"]["input_upper"] == len(body)
    audits = [p for s, _, p in env[2].requests if s.startswith("audit_repair")]
    assert len(audits) == 2
    for p in audits:
        assert p["sources"][0]["own_inventory"][0]["applies_to"] == "[redacted mapping]"
        assert "hiddenmark" not in str(p)


@pytest.mark.parametrize("warehouse", [False, True])
@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.parametrize("shape", ["nested", "keyed", "wrapped", "unknown"])
def test_nested_mapping_is_harvested_before_retry(env, monkeypatch, warehouse, echo, shape):
    if warehouse:
        warehouse_project(env)
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage != "repair":
            return
        attempts += 1
        row = answer["patches"][0]
        candidate = hidden_candidate(2)
        if attempts == 1:
            if shape == "nested":
                row.update(add_candidates=[[candidate]])
            elif shape == "keyed":
                row.update(add_candidates={"k": candidate})
            elif shape == "wrapped":
                row.update(replace_candidates=[dict(value=dict(inner=candidate))])
            else:
                answer["patches"] = [[candidate]]
        elif echo:
            row["add_questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="hiddenmark",
                    left_line=2,
                    right_line=4,
                )
            ]

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None and attempts == 1
    task, audit = resume(env, task)
    assert task["stage"] == "verify_warning" and attempts == 2
    assert audit["semantic_audit"]["repair"]["blocking_sources"] == (
        [B, D] if shape == "unknown" else [B]
    )
    assert "hiddenmark" not in str(
        (
            audit,
            receipts(env),
            generated_payload(env, task),
            [p for s, _, p in env[2].requests if s.startswith("audit_repair")],
        )
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "foreign",
        "missing",
        "other",
        "tokens",
        "reason",
        "counter",
        "fake_empty",
        "lost_pair",
        "lost_all",
    ],
)
def test_retry_metadata_bound_to_attempt(env, monkeypatch, mutation):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].update(target_ids=["t99"], add_candidates=[hidden_candidate(2)])

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        data = json.loads(row.response_json)
        assert data["_blocked_sources"] == [B]
        if mutation == "missing":
            del data["_blocked_sources"]
        elif mutation == "tokens":
            del data["_redaction_tokens"]
        elif mutation in ("lost_pair", "lost_all"):
            del data["_blocked_sources"], data["_redaction_tokens"]
            if mutation == "lost_all":
                del data["_restriction_sha256"]
        elif mutation == "fake_empty":
            del data["_redaction_tokens"]
            data["_redaction_mode"] = "empty"
        elif mutation == "reason":
            data["reason"] = "bogus"
        elif mutation == "counter":
            data["invalid_json_retry_attempt"] = data["task_attempt"]
        else:
            data["_blocked_sources"] = [D if mutation == "other" else "p99_s99"]
        row.response_json = json.dumps(data)
        db.commit()
    assert resume(env, task)[0]["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize(
    "mutation", ["null", "missing", "index", "field", "empty", "wrapper", "reverse"]
)
def test_success_mapping_bound_to_candidate(env, monkeypatch, mutation):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            candidate = hidden_candidate(2)
            if mutation == "empty":
                candidate["proposed_column"] = None
            answer["patches"][0]["add_candidates"] = [
                candidate,
                dict(term="other", summary="other", lines=[2, 2]),
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="succeeded")
        ).one()
        data = json.loads(row.response_json)
        answer = data["answer"]
        if mutation == "null":
            answer["_redaction_tokens"] = None
        elif mutation == "missing":
            del answer["_redaction_tokens"]
        elif mutation == "index":
            answer["_blocked_mappings"][0][1] = 1
        elif mutation == "field":
            answer["_blocked_mappings"][0][2] = ["predicate"]
        elif mutation == "reverse":
            answer["patches"][0]["add_candidates"].reverse()
        elif mutation == "wrapper":
            del data["_blocked_sources"]
        else:
            assert answer["_redaction_mode"] == "empty" and "_redaction_tokens" not in answer
        row.response_json = json.dumps(data)
        db.commit()
    task, audit = resume(env, task)
    if mutation == "empty":
        assert (
            task["stage"] == "verify_warning" and audit["candidates"][0]["physical_mapping_blocked"]
        )
    else:
        assert task["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_cross_piece_redaction_preserves_previous_candidate_restriction(env, monkeypatch):
    env[1].zone_a_max_batch_bytes = 256
    text = "# " + "a" * 180 + "\n# " + "b" * 180

    def transform(stage, model, payload, answer):
        if stage == "extract":
            row = answer["sources"][0]
            row["candidates"] = [
                dict(hidden_candidate(1), proposed_column="restricted", summary="hiddenmark")
                if row["source_id"] == A
                else hidden_candidate(2)
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "inventory")
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    saved = [r for r in receipts(env) if r["stage"] == "extract"]
    assert audit is None and len(saved) == 2
    assert saved[0]["_blocked_sources"] == [A] and "hiddenmark" not in str(saved)
    task, audit = resume(env, task)
    assert task["stage"] == "verify_warning" and len(audit["candidates"]) == 2
    assert all(c["physical_mapping_blocked"] for c in audit["candidates"])
    assert sum(s == "extract" for s, _, _ in env[2].requests) == 2


def test_repair_salt_binds_redacted_candidate(env, monkeypatch):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [
                dict(hidden_candidate(2), summary="hiddenmark")
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    marker = next(r for r in receipts(env) if r["stage"] == "repair")
    assert audit is None and "hiddenmark" not in str(marker)
    task, audit = resume(env, task)
    assert task["stage"] == "verify_warning" and audit["candidates"][0]["physical_mapping_blocked"]


@pytest.mark.parametrize("mutation", ["reverse", "erase_clean"])
def test_extract_rejects_changed_restriction_state(env, monkeypatch, mutation):
    def transform(stage, model, payload, answer):
        if stage == "extract" and mutation == "reverse":
            answer["sources"][0]["candidates"] = [
                hidden_candidate(1),
                dict(term="other", summary="other", lines=[1, 1]),
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_w1")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="extract", state="succeeded")
        ).one()
        data = json.loads(row.response_json)
        if mutation == "reverse":
            assert data["_blocked_sources"] == [A]
            data["answer"]["sources"][0]["candidates"].reverse()
        else:
            assert data["_blocked_sources"] == [] and data["_redaction_mode"] == "none"
            for key in ("_blocked_sources", "_redaction_mode", "_restriction_sha256"):
                del data[key]
        row.response_json = json.dumps(data)
        db.commit()
    assert resume(env, task)[0]["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize("blocked", [False, True])
def test_resume_660259f_extraction(env, monkeypatch, blocked):
    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        stop_before(patch, "audit_w1")
        task, audit = run(env)
    assert audit is None
    source = dict(
        source_id=A,
        claims=[dict(lines=[1, 1], term="sales", claim="Sales are recorded.", type="definition")],
        candidates=[],
    )
    answer = dict(sources=[source], questions=[])
    if blocked:
        source["candidates"].append(dict(term="item", summary="item", lines=[1, 1]))
        assert sha256(canonical_bytes(answer)).hexdigest()[:16] == "3eff4da2f860ef69"
        answer.update(
            _blocked_mappings=[[A, 0, ["column"]]],
            _redaction_tokens=["3eff4da2f860ef69", [[-1, 10, "c96e76ca42d91668cd89719015cab284"]]],
        )
    receipt = dict(
        _checkpoint="stage1-call-v3",
        kind="success",
        node_digest="f9331c5304a5a740c8720a316b34dc37a0e95f37a5accf57a9a5c481aeddff65",
        root="1:extract",
        path="",
        depth=0,
        request_sha256="bf0e9024a80c9f8da0011d064d8f32f46658cbbe3b5b7657727dd213334c5b79",
        task_attempt=1,
        accounting=dict(input_upper=5476, output_reserved=8000),
        stage="extract",
        role="primary",
        model="role-0",
        batch=1,
        answer=answer,
    )
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="extract")).one()
        row.response_json = json.dumps(receipt)
        db.commit()
    env[2].calls.clear()
    task, audit = resume(env, task)
    assert task["error_code"] != "CHECKPOINT_INCOMPLETE"
    assert task["stage"] == ("verify_warning" if blocked else "staged_candidate")
    assert not any(s.startswith("extract") for s, _, _ in env[2].calls)
    if blocked:
        assert audit["candidates"][0]["physical_mapping_blocked"]


@pytest.mark.parametrize("discovery", ["extract", "repair"])
def test_nested_physical_value_never_reaches_question_consumers(env, monkeypatch, discovery):
    def transform(stage, model, payload, answer):
        if stage == "extract" and discovery == stage:
            answer["sources"][0]["candidates"] = [
                dict(hidden_candidate(1), proposed_column={"inner": "hiddenmark"})
            ]
        if stage == "audit_w1" and model == MODELS[1] and discovery == "repair":
            answer["verdicts"][0].update(
                verdict="FAIL_REPAIRABLE", defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]
            )
        if stage == "repair":
            rows = {p["source_id"]: p for p in answer["patches"]}
            if discovery == stage:
                rows[A]["add_candidates"] = [
                    dict(hidden_candidate(1), proposed_column=["hiddenmark"])
                ]
            rows[B]["add_questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="hiddenmark",
                    left_line=2,
                    right_line=4,
                )
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    task, audit = resume(env, task)
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    detail = env[0].get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    reaudits = [p for s, _, p in env[2].requests if s.startswith("audit_repair")]
    assert len(reaudits) == 2
    assert "hiddenmark" not in str(
        (
            reaudits,
            audit["business_questions"],
            audit["pending_verification_items"],
            detail,
            receipts(env),
        )
    )


@pytest.mark.parametrize("ownership", ["missing", "conflict", "foreign", "invalid_lines"])
def test_warehouse_retry_requires_unique_evidence(env, monkeypatch, ownership):
    warehouse_project(env)
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage != "repair":
            return
        attempts += 1
        if attempts != 1:
            return
        row = answer["patches"][0]
        assert row["source_id"] == B
        candidate = dict(hidden_candidate(2), proposed_column="Delta")
        if ownership == "missing":
            del row["source_id"]
        elif ownership == "conflict":
            candidate.update(source_id=D, lines=[4, 4])
        elif ownership == "foreign":
            candidate.update(source_id=A, lines=[2, 2], proposed_column="Beta")
        else:
            candidate.update(lines=[1, 1], proposed_column="Beta")
        row["add_candidates"] = [candidate]

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None and attempts == 1
    marker = next(r for r in receipts(env) if r["kind"] == "validation_retry")
    assert marker.get("_blocked_sources") == ([B] if ownership == "invalid_lines" else [B, D])
    task, audit = resume(env, task)
    assert attempts == 2 and task["stage"] == "verify_warning"
    assert task["candidate_manifest_sha256"] is None
    assert audit["semantic_audit"]["repair"]["blocking_sources"] == marker["_blocked_sources"]


def test_warehouse_nullable_mapping_preserves_grounded_column(env):
    warehouse_project(env)

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(hidden_candidate(1), proposed_column="Alpha", proposed_predicate=None)
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    assert (
        task["stage"] == "staged_candidate" and audit["candidates"][0]["proposed_column"] == "Alpha"
    )


@pytest.mark.parametrize("warehouse", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_late_rejection_revokes_question_owners(env, monkeypatch, warehouse, restart):
    if warehouse:
        warehouse_project(env)
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract":
            if answer["sources"][0]["source_id"] == A:
                answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
                answer["questions"] = [
                    dict(
                        category="condition",
                        question="Which one?",
                        impact="Business risk",
                        left_line=1,
                        right_line=2,
                    )
                ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(verdict="PASS", defects=[])
                if vote["source_id"] == "p2_s1":
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]

    with monkeypatch.context() as patch:
        if restart:
            stop_before(patch, "cross_piece_audit")
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    if restart:
        assert audit is None
        task, audit = resume(env, task)
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert (
        not audit["business_questions"] and not generated_payload(env, task)["business_questions"]
    )
    assert "Business risk" not in str(audit["pending_verification_items"])
    assert audit["requires_human_review"] is False


def test_frozen_replacement_receipt_preserves_pre_patch_defects(env, monkeypatch):
    gateway = env[2]
    original = gateway.call_semantic_stage

    def call(**kwargs):
        answer = original(**kwargs)
        if kwargs["stage"] == "extract":
            answer["sources"][0]["unresolved_reason"] = "check"
        return answer

    gateway.call_semantic_stage = call
    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        stop_before(patch, "audit_repair")
        task, audit = run(env)
    assert audit is None and EXECUTION_V3["repair"] == "obligation-patch-v1"
    request = next(p for s, _, p in gateway.calls if s == "repair")
    assert request["sources"][0]["defects"] == [
        dict(code="UNRESOLVED_REFERENCE", detail="check"),
        dict(code="UNRESOLVED_REFERENCE"),
    ]
    assert any(r["kind"] == "success" and r["stage"] == "repair" for r in receipts(env))
    gateway.calls.clear()
    task, _ = resume(env, task)
    assert task["stage"] == "staged_candidate"
    assert [s for s, _, _ in gateway.calls] == ["audit_repair_w1"]


def test_four_source_mixed_outcomes_preserve_every_initial_vote(env):
    task, audit = mixed(env)
    receipt = audit["semantic_audit"]
    initial = receipt["round0_verifier_verdicts"]
    assert [[rows[key]["verdict"] for key in (A, B, C, D)] for rows in initial.values()] == [
        ["PASS", "FAIL_REPAIRABLE", "FAIL_BLOCKING", "PASS"],
        ["PASS", "PASS", "PASS", "FAIL_REPAIRABLE"],
    ]
    accepted = {
        key
        for key in (A, B, C, D)
        if all(rows[key]["verdict"] == "PASS" for rows in receipt["verifier_verdicts"].values())
    }
    assert accepted == {A, B, D}
    assert receipt["repair"]["eligible_sources"] == receipt["repair"]["reaudited_sources"] == [B, D]
    assert receipt["repair"]["blocking_sources"] == [C]
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None


@pytest.mark.parametrize(
    ("proposal", "secret", "impact"),
    [
        ({"hiddenmark": True}, "hiddenmark", "hiddenmark"),
        ([12345678], "12345678", "Cost 12345678"),
        ("987654", "987654", "Cost 987654."),
        ([987654], "987654", "Cost …987654."),
        ({"hidden-mark": True}, "hidden-mark", "Check db.hidden-mark."),
        ("weight = 987654", "987654", "Is weight = 987654kg?"),
        ("weight = 987654e3", "987654e3", "Is weight = 987654e3kg?"),
    ],
)
def test_nested_key_numeric_and_punctuated_restrictions_redact_questions(
    env, monkeypatch, proposal, secret, impact
):
    def transform(stage, model, payload, answer):
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][0].update(
                verdict="FAIL_REPAIRABLE", defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]
            )
        if stage == "repair":
            rows = {p["source_id"]: p for p in answer["patches"]}
            rows[A]["add_candidates"] = [dict(hidden_candidate(1), proposed_column=proposal)]
            rows[B]["add_questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact=impact,
                    left_line=2,
                    right_line=4,
                )
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    task, audit = resume(env, task)
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    detail = env[0].get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    reaudits = [p for s, _, p in env[2].requests if s.startswith("audit_repair")]
    assert len(reaudits) == 2
    assert secret not in str(
        (
            reaudits,
            audit["business_questions"],
            audit["pending_verification_items"],
            detail,
            receipts(env),
        )
    )


def test_numeric_boundary_preserves_decimal_and_exponent_continuations():
    from semantica_agent.modules.documents.semantic_extraction import (
        redaction_tokens,
        safe_question,
    )

    tokens = [redaction_tokens("0" * 16, {"987654"})]
    assert not safe_question(dict(impact="Cost 987654"), (), tokens=tokens)
    assert not safe_question(dict(impact="Cost 987654."), (), tokens=tokens)
    assert safe_question(dict(impact="Cost 987654.1"), (), tokens=tokens)
    assert safe_question(dict(impact="Cost 987654e3"), (), tokens=tokens)


def test_deleting_validation_retry_receipt_fails_closed(env, monkeypatch):
    attempts = 0

    def transform(stage, model, payload, answer):
        nonlocal attempts
        if stage == "repair":
            attempts += 1
            if attempts == 1:
                answer["patches"][0].update(
                    target_ids=["t99"], add_candidates=[hidden_candidate(2)]
                )

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None and attempts == 2
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        db.delete(row)
        db.commit()
    assert resume(env, task)[0]["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_split_repair_later_redaction_completes_without_salt_crash(env):
    def transform(stage, model, payload, answer):
        if stage != "repair":
            return
        patch = answer["patches"][0]
        if patch["source_id"] == B:
            patch["add_candidates"] = [
                dict(
                    term="item",
                    summary="hiddenmark",
                    lines=[2, 2],
                    proposed_column="other_secret",
                )
            ]
        else:
            patch["add_candidates"] = [hidden_candidate(4)]

    task, audit = mixed(env, "PASS", respond=split, transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert sorted(audit["semantic_audit"]["repair"]["blocking_sources"]) == [B, D]
    assert "hiddenmark" not in str((task, audit, receipts(env)))
    assert "other_secret" not in str((task, audit, receipts(env)))
    from semantica_agent.modules.documents.checkpoints import _decode_node

    with Session(env[0].app.state.engine) as db:
        for row in db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="succeeded")
        ):
            _decode_node(row, row.response_json, 1, strict_restrictions=True)


def test_deleting_latest_validation_retry_before_retry_fails_closed(env, monkeypatch):
    def transform(stage, model, payload, answer):
        if stage == "repair":
            answer["patches"][0].update(target_ids=["t99"], add_candidates=[hidden_candidate(2)])

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        db.delete(row)
        db.commit()
    assert resume(env, task)[0]["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_duplicate_disputed_claims_do_not_share_single_net_removal(env, monkeypatch):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [
                claim("wrong", 2),
                claim("wrong", 2),
                claim("still wrong", 2),
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2", "m3")
            ]
        if stage == "repair":
            by_claim = {m["id"]: m["claim"] for m in payload["current"]["mentions"]}
            seen_wrong = 0
            for patch in answer["patches"]:
                if patch["source_id"] != B:
                    continue
                rep = patch["replace_mentions"][0]
                if by_claim[rep["mention_id"]] == "wrong":
                    seen_wrong += 1
                    rep["value"] = claim("fixed one" if seen_wrong == 1 else "fixed two", 2)
                else:
                    rep["value"] = claim("wrong", 2)

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    task, audit = resume(env, task)
    repair = audit["semantic_audit"]["repair"]
    assert repair["unresolved_targets"] and repair["successful_components"] == 1
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong", "wrong", "still wrong"]


def test_explicit_noop_replacement_preserves_id_when_sibling_copies_content(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("first", 2), claim("second", 2)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2")
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch["replace_mentions"][0]["value"] = claim("second", 2)

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["error_code"] is None
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["first", "second"]


def test_same_line_replacement_cancellation_preserves_unresolved_defect(env, monkeypatch):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2), claim("still wrong", 2)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", claim_id=m) for m in ("m1", "m2")
            ]
        if stage == "repair":
            by_claim = {m["id"]: m["claim"] for m in payload["current"]["mentions"]}
            for patch in answer["patches"]:
                if patch["source_id"] != B:
                    continue
                rep = patch["replace_mentions"][0]
                if by_claim[rep["mention_id"]] == "wrong":
                    rep["value"] = claim("still wrong", 2)
                else:
                    rep["value"] = claim("fixed " + B, 2)

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    task, audit = resume(env, task)
    repair = audit["semantic_audit"]["repair"]
    assert repair["unresolved_targets"] and repair["successful_components"] == 1
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong", "still wrong"]


def test_warehouse_character_subdivision_preserves_grounded_mapping(env):
    warehouse_project(env)
    client, _, gateway = env
    original = gateway.call_semantic_stage
    subdivided = False

    def call(*, stage, model, payload, **kwargs):
        nonlocal subdivided
        if stage == "extract" and not payload["execution"]["path"] and not subdivided:
            subdivided = True
            error(stage)
        answer = original(stage=stage, model=model, payload=payload, **kwargs)
        if stage == "extract" and payload["execution"]["path"] == "L":
            answer["sources"][0]["candidates"] = [
                dict(term="item", summary="item", lines=[1, 1], proposed_column="Alpha")
            ]
        return answer

    gateway.call_semantic_stage = call
    task, audit = run(env, "Alpha " + "a" * 194)
    assert task["stage"] == "staged_candidate" and task["candidate_manifest_sha256"]
    assert audit["candidates"][0]["proposed_column"] == "Alpha"


@pytest.mark.parametrize(
    ("source_text", "predicate"),
    [
        ("0.987654 < x", "987654 < x"),
        ("x = 10.e5", "x = 10"),
        ("x = db12.table", "x = db12"),
        ("x = col12extra", "x = col12"),
    ],
)
def test_warehouse_rejects_truncated_and_decimal_suffix_predicates(env, source_text, predicate):
    warehouse_project(env)

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(term="item", summary="item", lines=[1, 1], proposed_predicate=predicate)
            ]

    task, audit = mixed(
        env, "PASS", text=f"{source_text}\n# Beta\n# Gamma\n# Delta", transform=transform
    )
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert audit["candidates"][0]["physical_mapping_blocked"]


def test_unsupported_claim_evidence_does_not_authorize_question_only_repair(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="Ambiguous",
                    left_line=2,
                    right_line=3,
                )
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", evidence=dict(lines=[2, 2]))
            ]
        if stage == "repair":
            target = next((t for t in payload["targets"] if t["source_id"] == B), None)
            if target is not None:
                assert target["writable_mentions"] == ["m1"] and not target["writable_questions"]
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions")
                    patch["remove_questions"] = ["q1"]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert (
        generated_payload(env, task)["business_questions"]
        and audit["semantic_audit"]["repair"]["unresolved_targets"]
    )
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong"]


def test_batched_repair_deduplicates_readonly_evidence_present_in_sources(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="Ambiguous",
                    left_line=2,
                    right_line=4,
                )
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = []

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and audit is not None
    repairs = [p for s, _, p in env[2].requests if s == "repair"]
    assert len(repairs) == 1
    source_ids = {s["id"] for s in repairs[0]["sources"]}
    readonly_ids = {r["source_id"] for r in repairs[0]["readonly"]}
    assert {B, D} <= source_ids and not (source_ids & readonly_ids)


def test_unmatched_claim_evidence_falls_back_to_mentions_not_question(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="Ambiguous",
                    left_line=3,
                    right_line=4,
                )
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", evidence=dict(lines=[3, 3]))
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch["remove_questions"] = ["q1"]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    repairs = [p for s, _, p in env[2].requests if s == "repair"]
    target = next(t for t in repairs[0]["targets"] if t["source_id"] == B)
    assert target["writable_mentions"] == ["m1"] and not target["writable_questions"]
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong"]


@pytest.mark.parametrize("code", ["NEGATION_INVERSION", "CONDITION_OMISSION"])
def test_claim_bound_defect_cannot_resolve_via_candidate_addition(env, code):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code=code, claim_id="m1", evidence=dict(lines=[2, 2]))
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch["add_candidates"] = [dict(term="item", summary="note", lines=[2, 2])]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert audit["semantic_audit"]["repair"]["unresolved_targets"]
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong"]


def test_unresolved_resolution_does_not_credit_unchanged_claim_target(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch.update(resolution="UNRESOLVED", reason="still unclear")

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert task["stage"] == "verify_warning" and repair["unresolved_targets"]
    assert repair["successful_components"] == 1


@pytest.mark.parametrize(
    ("source_text", "predicate"),
    [
        ("x = 10.e5", "x = 10"),
        ("x = db12.table", "x = db12"),
        ("x = db12.table", "db12"),
        ("x = db12.table", "table"),
    ],
)
def test_warehouse_rejected_truncated_predicate_redacted_in_summary(
    env, monkeypatch, source_text, predicate
):
    warehouse_project(env)

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(
                    term="item",
                    summary=f"echo {predicate}",
                    lines=[1, 1],
                    proposed_predicate=predicate,
                )
            ]

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(
            env, "PASS", text=f"{source_text}\n# Beta\n# Gamma\n# Delta", transform=transform
        )
    assert audit is None
    task, audit = resume(env, task)
    detail = env[0].get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    assert task["stage"] == "verify_warning" and audit["candidates"][0]["physical_mapping_blocked"]
    top_opaque = {
        "node_digest",
        "plan_digest",
        "request_sha256",
        "dependency_digest",
        "call_id",
        "_restriction_sha256",
        "original_result_digest",
        "target_digest",
        "inventory_digest",
        "initial_vote_digest",
    }

    def strip_protocol_digests(rows):
        cleaned = []
        for row in rows:
            item = {k: v for k, v in row.items() if k not in top_opaque}
            for meta_key in ("execution", "repair"):
                if isinstance(item.get(meta_key), dict):
                    item[meta_key] = {
                        k: v for k, v in item[meta_key].items() if k not in top_opaque
                    }
            cleaned.append(item)
        return cleaned

    assert predicate not in str(
        (
            audit["candidates"],
            detail["structured_candidates"],
            strip_protocol_digests(receipts(env)),
            generated_payload(env, task),
        )
    )


def test_unrelated_candidate_does_not_suppress_unsupported_claim_fallback(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
            answer["sources"][1]["candidates"] = [dict(term="item", summary="note", lines=[3, 3])]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNSUPPORTED_CLAIM", evidence=dict(lines=[3, 3]))
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch["remove_candidates"] = ["c1"]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    repairs = [p for s, _, p in env[2].requests if s == "repair"]
    target = next(t for t in repairs[0]["targets"] if t["source_id"] == B)
    assert target["writable_mentions"] == ["m1"] and not target["writable_candidates"]
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong"]


@pytest.mark.parametrize("code", ["CONDITION_OMISSION", "EXCEPTION_OMISSION"])
def test_candidate_deletion_does_not_resolve_claim_omission(env, code):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
            answer["sources"][1]["candidates"] = [dict(term="item", summary="note", lines=[3, 3])]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [dict(code=code, evidence=dict(lines=[3, 3]))]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch["remove_candidates"] = ["c1"]

    task, audit = mixed(env, "PASS", text=TWO_LINES, transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert audit["semantic_audit"]["repair"]["unresolved_targets"]


def test_question_deletion_alone_does_not_resolve_unresolved_mention(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [claim("wrong", 2)]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which?",
                    impact="Ambiguous",
                    left_line=2,
                    right_line=4,
                )
            ]
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1]["defects"] = [
                dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[2, 2]))
            ]
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch.pop("replace_mentions", None)
                    patch["remove_questions"] = ["q1"]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert audit["semantic_audit"]["repair"]["unresolved_targets"]
    assert [
        m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"] if m["start_line"] == 2
    ] == ["wrong"]


def test_skip_reason_change_does_not_resolve_missing_obligation(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1].update(claims=[], skip_reason="intro")
        if stage == "inventory_w1" and model == MODELS[2]:
            answer["inventories"][1]["obligations"] = []
        if stage == "audit_w1" and model == MODELS[1]:
            answer["verdicts"][1].update(
                verdict="FAIL_REPAIRABLE",
                dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                defects=[dict(code="MISSING_OBLIGATION", evidence=dict(lines=[2, 2]))],
            )
        if stage == "audit_w1" and model == MODELS[2]:
            answer["verdicts"][1].update(verdict="PASS", dispositions=[], defects=[])
        if stage == "repair":
            answer["patches"].append(
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    resolution="SKIPPED_NON_SEMANTIC",
                    reason="image of calendar",
                )
            )

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["candidate_manifest_sha256"] is None
    assert audit["semantic_audit"]["repair"]["unresolved_targets"]
    row = next(r for r in audit["semantic_audit"]["source_coverage"] if r["source_id"] == B)
    assert row["skip_reason"] == "intro"


def test_deleted_clean_repair_child_receipt_fails_closed(env, monkeypatch):
    env[1].stage1_max_repair_calls_per_piece = 3

    def split(stage, model, payload):
        if stage == "repair" and not payload["execution"]["path"]:
            error("repair")

    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kw):
        node = kw["node_call"].node
        if node.stage_family == "repair" and node.path == "R":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", interrupt)
        task, audit = mixed(env, "PASS", respond=split)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="succeeded")
        ).one()
        assert json.loads(row.response_json)["path"] == "L"
        db.delete(row)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert [p["execution"]["path"] for s, _, p in env[2].requests if s == "repair"] == ["", "L"]


@pytest.mark.parametrize("blocker", ["FAIL_BLOCKING", "INCOMPLETE"])
def test_untouched_safe_question_on_blocking_source_preserved_internally(env, blocker):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which applies?",
                    impact="Scope check",
                    left_line=1,
                    right_line=3,
                )
            ]

    task, audit = mixed(env, blocker, transform=transform)
    assert task["stage"] == "verify_warning" and not audit["business_questions"]
    assert generated_payload(env, task)["business_questions"][0]["question"] == "Which applies?"


def test_repair_exhausted_invalid_json_fails_task(env):
    def respond(stage, model, payload):
        if stage == "repair":
            error("repair", "MIGRATION_MODEL_INVALID_JSON")

    task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    assert task["stage"] == "failed" and task["error_code"] == "MIGRATION_MODEL_INVALID_JSON"


def test_unsafe_repair_question_blocks_writer_and_does_not_promote_unchanged_source(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which applies?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == D:
                    vote.update(verdict="PASS", defects=[])
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
        if stage == "repair":
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    add_questions=[
                        dict(
                            category="formula",
                            question="Which primary key?",
                            impact="Schema mismatch",
                            left_line=1,
                            right_line=2,
                        )
                    ],
                )
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert task["stage"] == "verify_warning" and not called(env, "audit_repair")
    assert repair["successful_components"] == 0 and repair["unresolved_targets"]
    assert repair["blocking_sources"] == [B]
    assert {m["start_line"] for m in audit["verified_mentions"]} == {1, 3, 4}


@pytest.mark.parametrize("reverse_lines", [False, True])
def test_shared_question_cancellation_across_sources_gets_no_repair_credit(env, reverse_lines):
    shared = dict(
        category="condition",
        question="Which applies?",
        impact="Scope check",
        left_line=2,
        right_line=4,
    )
    readded = dict(shared, left_line=4, right_line=2) if reverse_lines else shared

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if (vote["source_id"], model) in ((B, MODELS[1]), (D, MODELS[2])):
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
        if stage == "repair":
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    remove_questions=["q1"],
                ),
                dict(
                    source_id=D,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == D],
                    add_questions=[readded],
                ),
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert repair["component_count"] == 1
    assert task["stage"] == "verify_warning" and not called(env, "audit_repair")
    assert repair["successful_components"] == 0 and len(repair["unresolved_targets"]) == 2
    assert {m["start_line"] for m in audit["verified_mentions"]} == {1, 3}


@pytest.mark.parametrize("mode", ["remove", "replace"])
def test_shared_question_edit_attributes_touched_source_to_actual_writer(env, mode):
    shared = dict(
        category="condition",
        question="Which applies?",
        impact="Scope check",
        left_line=2,
        right_line=4,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if (vote["source_id"], model) == (B, MODELS[1]):
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
        if stage == "repair":
            b_patch = dict(
                source_id=B,
                target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
            )
            if mode == "remove":
                b_patch["remove_questions"] = ["q1"]
            else:
                b_patch["replace_questions"] = [
                    dict(question_id="q1", value=dict(shared, question="Clarified?"))
                ]
            d_claim = next(m for m in payload["current"]["mentions"] if m["source_id"] == D)
            d_patch = dict(
                source_id=D,
                target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == D],
                replace_mentions=[
                    dict(
                        mention_id=d_claim["id"],
                        value=dict(
                            lines=d_claim["lines"],
                            term=d_claim["term"],
                            type=d_claim["type"],
                            claim=d_claim["claim"],
                        ),
                    )
                ],
            )
            answer["patches"] = [b_patch, d_patch]

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert repair["touched_sources"] == [B]
    assert repair["reaudited_sources"] == [B, D]


def test_success_receipt_with_spurious_capacity_reason_fails_closed(env, monkeypatch):
    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS")
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="succeeded")
        ).one()
        data = json.loads(row.response_json)
        data["capacity_reason"] = "finish_length"
        row.response_json = json.dumps(data)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_split_output_limit_converted_to_terminal_fails_closed(env, monkeypatch):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    def split_root(stage, model, payload):
        if stage == "repair" and not payload["execution"]["path"]:
            error("repair")

    invoke = Checkpoints.invoke_call

    def interrupt(self, *args, **kw):
        node = kw["node_call"].node
        if node.stage_family == "repair" and node.path == "L":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", interrupt)
        task, audit = mixed(env, "PASS", respond=split_root)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("children", None)
        data.pop("capacity_reason", None)
        row.response_json = json.dumps(data)
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        ledger = json.loads(batch.verified_json)
        ledger["_restriction_ledger"][row.call_id][1] = "terminal"
        ledger["_restriction_ledger"][row.call_id][5] = sha256(
            row.response_json.encode()
        ).hexdigest()
        batch.verified_json = json.dumps(ledger)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_warehouse_redaction_caches_grounding_across_same_anchor_claims(monkeypatch):
    from time import perf_counter

    from semantica_agent.modules.documents import semantic_migration as sm
    from semantica_agent.modules.documents.semantic_extraction import redaction_tokens

    (span,) = group_spans(Piece([dict(line_no=1, section_id="s", text="A" * 1999)], []), 1)
    tokens = [redaction_tokens("0" * 16, {f"field{i:03}" for i in range(64)})]
    data = {
        "sources": [
            dict(
                source_id=A,
                claims=[
                    dict(lines=[1, 1], type="definition", term="a", claim=str(i)) for i in range(16)
                ],
            )
        ]
    }
    calls = 0
    real = sm.filter_grounded_tokens

    def counted(folded, token_sets):
        nonlocal calls
        calls += 1
        return real(folded, token_sets)

    monkeypatch.setattr(sm, "filter_grounded_tokens", counted)
    start = perf_counter()
    sm._redact_answer(data, {A: span}, (), tokens)
    assert calls == 1 and perf_counter() - start < 0.2


def test_corrupt_sent_marker_with_forged_reason_and_diagnostic_fails_closed(env, monkeypatch):
    def respond(stage, model, payload):
        if stage == "repair":
            raise TimeoutError

    task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data.update(
            reason="MIGRATION_MODEL_OUTPUT_LIMIT",
            capacity_reason="finish_length",
            diagnostic=False,
        )
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_validation_retry_missing_diagnostic_or_error_types_fails_closed(env, monkeypatch):
    calls = 0

    def respond(stage, model, payload):
        nonlocal calls
        if stage == "repair":
            calls += 1
            if calls == 1:
                return dict(patches=[])

    retry_node = Checkpoints._retry_node

    def stop_after_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_retry)
        task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        data = json.loads(row.response_json)
        data.pop("diagnostic", None)
        data.pop("error_types", None)
        row.response_json = json.dumps(data)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_duplicate_json_retry_markers_same_attempt_fail_closed(env, monkeypatch):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    calls = 0

    def respond(stage, model, payload):
        nonlocal calls
        if stage == "repair":
            calls += 1
            if calls == 1:
                error("repair", "MIGRATION_MODEL_INVALID_JSON")

    retry_node = Checkpoints._retry_node

    def stop_after_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_retry)
        task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        orig = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")
        ).one()
        dup = ZoneAMigrationCall(
            call_id=orig.call_id + "_dup",
            task_id=orig.task_id,
            batch_number=orig.batch_number,
            stage=orig.stage,
            role=orig.role,
            model_name=orig.model_name,
            request_sha256=orig.request_sha256,
            state=orig.state,
            error_code=orig.error_code,
            response_json=orig.response_json,
            created_at=orig.created_at,
            updated_at=orig.updated_at,
        )
        db.add(dup)
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        ledger = json.loads(batch.verified_json)
        ledger["_restriction_ledger"][dup.call_id] = list(
            ledger["_restriction_ledger"][orig.call_id]
        )
        batch.verified_json = json.dumps(ledger)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_shared_question_remove_and_modified_add_preserves_both_writers(env):
    shared = dict(
        category="condition",
        question="Which applies?",
        impact="Scope check",
        left_line=2,
        right_line=4,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if (vote["source_id"], model) in ((B, MODELS[1]), (D, MODELS[2])):
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
        if stage == "repair":
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    remove_questions=["q1"],
                ),
                dict(
                    source_id=D,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == D],
                    add_questions=[dict(shared, question="Which rule applies?")],
                ),
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert repair["touched_sources"] == [B, D]
    assert repair["reaudited_sources"] == [B, D]


def test_audit_request_caches_grounding_across_shared_source_obligations(monkeypatch):
    from semantica_agent.modules.documents import semantic_migration as sm
    from semantica_agent.modules.documents.semantic_extraction import (
        Stage1ExtractResponse,
        Stage1SpanCoverage,
        redaction_tokens,
    )
    from semantica_agent.semantic_audit.contracts import (
        ObligationItem,
        SourceObligationInventory,
    )
    from semantica_agent.semantic_audit.wire import EvidenceIndex

    piece = Piece([dict(line_no=1, section_id="s", text="A" * 500)], [])
    (span,) = group_spans(piece, 1)
    ev = EvidenceIndex([span]).full_line(1)
    obligations = [
        ObligationItem(
            id=f"o{i}", kind="FACT", polarity="REQUIRED", source_span="A", applies_to=f"item {i}"
        )
        for i in range(16)
    ]
    own = {A: SourceObligationInventory(source_id=A, obligations=obligations)}
    items = {A: [sm.AuditWorkItem("obligation", o.id, (ev,), ()) for o in obligations]}
    extraction = Stage1ExtractResponse(
        mentions=[],
        candidates=[],
        source_coverage=[
            Stage1SpanCoverage(
                source_id=A,
                start_line=1,
                end_line=1,
                disposition="SKIPPED_NON_SEMANTIC",
                skip_reason="empty",
                mention_ids=[],
            )
        ],
    )
    tokens = [redaction_tokens("0" * 16, {f"field{i:03}" for i in range(16)})]
    calls = 0
    real = sm.filter_grounded_tokens

    def counted(folded, token_sets):
        nonlocal calls
        calls += 1
        return real(folded, token_sets)

    monkeypatch.setattr(sm, "filter_grounded_tokens", counted)
    sm._audit_request(
        piece,
        [span],
        {A: span},
        items,
        extraction,
        own,
        "verifier_1",
        defaultdict(list),
        tokens,
        {A: span},
    )
    assert calls == 1


def test_nested_proposed_column_with_other_source_id_does_not_strand_task(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(
                    term="item",
                    summary="item",
                    lines=[1, 1],
                    proposed_column={B: dict(proposed_column="secret_col")},
                )
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["outstanding_call_id"] is None
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert "secret_col" not in str((task, audit, receipts(env), generated_payload(env, task)))


def test_tampered_saved_audit_vote_fails_closed(env, monkeypatch):
    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS")
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="audit_w1", state="succeeded")
        ).all()
        target = next(r for r in rows if "FAIL_REPAIRABLE" in r.response_json)
        data = json.loads(target.response_json)
        for vote in data["answer"]["verdicts"]:
            if vote["source_id"] == B:
                vote.update(verdict="PASS", defects=[])
        target.response_json = json.dumps(data)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_restart_after_validation_retry_with_tokens_does_not_rebuild_under_lock(env, monkeypatch):
    from semantica_agent.modules.documents import semantic_migration as sm

    calls = 0

    def respond(stage, model, payload):
        nonlocal calls
        if stage == "repair":
            calls += 1
            if calls == 1:
                return dict(
                    patches=[
                        dict(
                            source_id=B,
                            target_ids=["missing_target"],
                            add_candidates=[hidden_candidate(2)],
                        )
                    ]
                )

    retry_node = Checkpoints._retry_node

    def stop_after_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_retry)
        task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None

    locked = False
    rebuilt_under_lock = []
    real_lock = Checkpoints.lock
    real_repair_payload = sm.Runner.repair_payload

    def tracked_lock(self, session):
        nonlocal locked
        locked = True
        orig_close = session.close

        def close_and_clear():
            nonlocal locked
            locked = False
            return orig_close()

        session.close = close_and_clear
        return real_lock(self, session)

    def tracked_repair_payload(self, payload):
        if locked:
            rebuilt_under_lock.append(True)
        return real_repair_payload(self, payload)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "lock", tracked_lock)
        patch.setattr(sm.Runner, "repair_payload", tracked_repair_payload)
        resumed, _ = resume(env, task)
    assert resumed["stage"] == "verify_warning" and not rebuilt_under_lock


def test_late_mapping_redaction_includes_redacted_source_in_touched_sources(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch["add_candidates"] = [hidden_candidate(2)]

    task, audit = mixed(env, "PASS", transform=transform)
    repair = audit["semantic_audit"]["repair"]
    assert task["stage"] == "verify_warning"
    assert A in repair["touched_sources"] and A in repair["reaudited_sources"]


def test_lone_surrogate_in_rejected_proposed_column_does_not_strand_task(env):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(
                    term="item",
                    summary="item",
                    lines=[1, 1],
                    proposed_column="bad_\ud800_col",
                )
            ]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and task["outstanding_call_id"] is None
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]


def test_null_redaction_tokens_on_saved_extract_fails_closed(env, monkeypatch):
    with monkeypatch.context() as patch:
        stop_before(patch, "audit_w1")
        task, audit = mixed(env, "PASS")
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="extract", state="succeeded")
        ).one()
        data = json.loads(row.response_json)
        data["_redaction_tokens"] = None
        row.response_json = json.dumps(data)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_split_repair_and_replay_do_not_build_child_requests_under_lock(env, monkeypatch):
    from semantica_agent.modules.documents import semantic_repair as sr

    def split_root(stage, model, payload):
        if stage == "repair" and not payload["execution"]["path"]:
            error("repair")

    locked = False
    built_under_lock = []
    real_lock = Checkpoints.lock
    real_repair_request = sr.repair_request
    invoke = Checkpoints.invoke_call

    def tracked_lock(self, session):
        nonlocal locked
        locked = True
        orig_close = session.close

        def close_and_clear():
            nonlocal locked
            locked = False
            return orig_close()

        session.close = close_and_clear
        return real_lock(self, session)

    def tracked_repair_request(*args, **kw):
        if locked:
            built_under_lock.append(True)
        return real_repair_request(*args, **kw)

    def interrupt_r(self, *args, **kw):
        node = kw["node_call"].node
        if node.stage_family == "repair" and node.path == "R":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "lock", tracked_lock)
        patch.setattr(sr, "repair_request", tracked_repair_request)
        patch.setattr(Checkpoints, "invoke_call", interrupt_r)
        task, audit = mixed(env, "PASS", respond=split_root)
    assert audit is None and not built_under_lock
    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "lock", tracked_lock)
        patch.setattr(sr, "repair_request", tracked_repair_request)
        resumed, _ = resume(env, task)
    assert resumed["stage"] == "staged_candidate" and not built_under_lock


def test_cross_piece_redacted_question_reaudit_recomputes_quorum_and_preserves_round0(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which hiddenmark applies?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(verdict="PASS", defects=[])
                if vote["source_id"] == "p2_s1":
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith("audit_repair_redacted") and model == MODELS[1]:
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(
                        verdict="INCOMPLETE",
                        defects=[dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[2, 2]))],
                    )

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in sa["repair"]["blocking_sources"]
    assert B in sa["defects_by_source"]
    assert all(m["start_line"] != 2 for m in audit["verified_mentions"])
    assert sa["round0_verifier_verdicts"]["verifier_1"][B]["verdict"] == "PASS"
    assert sa["verifier_verdicts"]["verifier_1"][B]["verdict"] == "INCOMPLETE"


def test_frozen_replacement_v1_timeout_receipt_resumes_after_reconciliation(env, monkeypatch):
    def timeout_repair(stage, model, payload):
        if stage == "repair":
            raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", respond=timeout_repair)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("diagnostic", None)
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )
    env[2].call_semantic_stage = lambda **kw: (
        dict(
            sources=[
                dict(
                    source_id=s["id"],
                    claims=[claim("fixed " + s["id"], s["rows"][0][0])],
                    candidates=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )
        if kw["stage"] == "repair"
        else dict(
            verdicts=[
                dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in s.get("own_inventory", [])
                    ],
                    defects=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )
    )
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "staged_candidate"


def test_concurrent_split_between_prescan_and_lock_does_not_build_children_under_lock(
    env, monkeypatch
):
    from semantica_agent.modules.documents import semantic_repair as sr
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    def split_root(stage, model, payload):
        if stage == "repair" and not payload["execution"]["path"]:
            error("repair")

    invoke = Checkpoints.invoke_call

    def interrupt_l(self, *args, **kw):
        node = kw["node_call"].node
        if node.stage_family == "repair" and node.path == "L":
            raise Superseded
        return invoke(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", interrupt_l)
        task, audit = mixed(env, "PASS", respond=split_root)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        split_row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")
        ).one()
        saved_split = dict(
            call_id=split_row.call_id,
            task_id=split_row.task_id,
            batch_number=split_row.batch_number,
            stage=split_row.stage,
            role=split_row.role,
            model_name=split_row.model_name,
            request_sha256=split_row.request_sha256,
            state=split_row.state,
            error_code=split_row.error_code,
            response_json=split_row.response_json,
            created_at=split_row.created_at,
            updated_at=split_row.updated_at,
        )
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        ledger = json.loads(batch.verified_json)
        saved_entry = ledger["_restriction_ledger"].pop(split_row.call_id)
        batch.verified_json = json.dumps(ledger)
        db.delete(split_row)
        db.commit()

    locked = False
    injected = False
    in_repair = False
    built_under_lock = []
    real_lock = Checkpoints.lock
    real_invoke_node = Checkpoints.invoke_node
    real_repair_request = sr.repair_request

    def tracked_invoke_node(self, number, stage, *args, **kw):
        nonlocal in_repair
        prev = in_repair
        in_repair = stage == "repair"
        try:
            return real_invoke_node(self, number, stage, *args, **kw)
        finally:
            in_repair = prev

    def racing_lock(self, session):
        nonlocal locked, injected
        if in_repair and not injected:
            with Session(env[0].app.state.engine) as other, other.begin():
                other.add(ZoneAMigrationCall(**saved_split))
                b = other.get(ZoneAMigrationBatch, (task["task_id"], 1))
                lg = json.loads(b.verified_json)
                lg["_restriction_ledger"][saved_split["call_id"]] = saved_entry
                b.verified_json = json.dumps(lg)
            injected = True
        locked = True
        orig_close = session.close

        def close_and_clear():
            nonlocal locked
            locked = False
            return orig_close()

        session.close = close_and_clear
        return real_lock(self, session)

    def tracked_repair_request(*args, **kw):
        if locked:
            built_under_lock.append(True)
        return real_repair_request(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_node", tracked_invoke_node)
        patch.setattr(Checkpoints, "lock", racing_lock)
        patch.setattr(sr, "repair_request", tracked_repair_request)
        resumed, _ = resume(env, task)
    assert injected and resumed["stage"] == "staged_candidate" and not built_under_lock


def test_ledger_verification_avoids_per_batch_deferred_queries(env, monkeypatch):
    from sqlalchemy import event

    env[1].zone_a_max_batch_bytes = 200
    text = "\n".join(f"# {'x' * 140} {i}" for i in range(5))
    in_lookup = False
    per_lookup = []
    current = 0
    real_lookup = Checkpoints.lookup_node

    def tracked_lookup(self, *args, **kw):
        nonlocal in_lookup, current
        in_lookup = True
        current = 0
        try:
            return real_lookup(self, *args, **kw)
        finally:
            in_lookup = False
            per_lookup.append(current)

    def before_cursor_execute(conn, cursor, statement, params, context, executemany):
        nonlocal current
        if in_lookup and "SELECT" in statement and "zone_a_migration_batches" in statement:
            current += 1

    event.listen(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Checkpoints, "lookup_node", tracked_lookup)
            task, _ = run(env, text)
    finally:
        event.remove(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    assert task["stage"] == "staged_candidate"
    assert per_lookup and max(per_lookup) <= 1


def test_prewarm_ignores_sibling_redaction_tokens_under_tight_input_limit(env, monkeypatch):
    r_calls = 0

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"][0]["claim"] = "# Beta " + " ".join(["hiddenmark"] * 30)

    def respond(stage, model, payload):
        nonlocal r_calls
        if stage != "repair":
            return None
        path = payload["execution"]["path"]
        if not path:
            error("repair")
        if path == "R":
            r_calls += 1
            if r_calls == 1:
                return dict(
                    patches=[
                        dict(
                            source_id=D,
                            target_ids=["missing_target"],
                            add_candidates=[hidden_candidate(4)],
                        )
                    ]
                )
        return None

    retry_node = Checkpoints._retry_node

    def stop_after_r_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_r_retry)
        task, audit = mixed(env, "PASS", respond=respond, transform=transform)
    assert audit is None
    l_calls = [r for r in receipts(env) if r["stage"] == "repair" and r.get("path") == "L"]
    assert len(l_calls) == 1
    l_input_upper = l_calls[0]["accounting"]["input_upper"]
    with monkeypatch.context() as patch:
        from semantica_agent.modules.documents import semantic_migration as sm

        real_repair_payload = sm.Runner.repair_payload

        def bounded_payload(self, payload):
            out = real_repair_payload(self, payload)
            if payload["sources"][0]["id"] == B:
                assert not self.rejected_tokens
                body_len = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
                assert body_len <= l_input_upper + 200
            return out

        patch.setattr(sm.Runner, "repair_payload", bounded_payload)
        resumed, audit = resume(env, task)
    assert resumed["stage"] == "verify_warning"
    assert audit["semantic_audit"]["repair"]["successful_components"] == 2


def test_frozen_replacement_v1_timeout_with_inventory_echo_resumes(env, monkeypatch):
    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [hidden_candidate(1)]
        if stage == "inventory_w1":
            for row in answer["inventories"]:
                for ob in row["obligations"]:
                    ob["applies_to"] = "hiddenmark"

    def timeout_repair(stage, model, payload):
        if stage == "audit_w1" and model == MODELS[2]:
            raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", respond=timeout_repair, transform=transform)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="audit_w1", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("diagnostic", None)
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )

    def resume_call(**kw):
        if kw["stage"].startswith("cross_piece_audit"):
            return dict(verdict="PASS", defects=[])
        return dict(
            verdicts=[
                dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in s.get("own_inventory", [])
                    ],
                    defects=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )

    env[2].call_semantic_stage = resume_call
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "verify_warning" and audit is not None


def test_cross_piece_question_only_repair_revoked_when_later_piece_discovers_secret(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# Beta\n" + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if payload["sources"][0]["id"] == B:
                answer["patches"] = [
                    dict(
                        source_id=B,
                        target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                        add_questions=[
                            dict(
                                category="condition",
                                question="Which hiddenmark?",
                                impact="Scope check",
                                left_line=2,
                                right_line=3,
                            )
                        ],
                    )
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(4)]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in called(env, "audit_repair").get(MODELS[1], set())
    assert (
        not audit["business_questions"] and not generated_payload(env, task)["business_questions"]
    )
    assert B in sa["repair"]["blocking_sources"]
    assert sa["repair"]["unresolved_targets"]
    assert sa["repair"]["successful_components"] == 1
    assert sa["verifier_verdicts"]["verifier_1"][B]["verdict"] == "FAIL_REPAIRABLE"
    assert all(m["start_line"] not in (2, 3) for m in audit["verified_mentions"])


def test_cross_piece_late_reaudit_merges_defects_without_overwriting_existing(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which hiddenmark applies?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if payload["sources"][0]["id"] == B:
                answer["patches"] = [
                    dict(
                        source_id=B,
                        target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    )
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith("audit_repair_redacted") and model == MODELS[1]:
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(
                        verdict="INCOMPLETE",
                        defects=[dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[2, 2]))],
                    )

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    codes = {d["code"] for d in audit["semantic_audit"]["defects_by_source"][B]}
    assert {"CONDITION_OMISSION", "UNRESOLVED_REFERENCE"} <= codes


def test_final_redaction_batches_ledger_reads_without_per_batch_deferred_queries(env, monkeypatch):
    from sqlalchemy import event

    env[1].zone_a_max_batch_bytes = 200
    text = "\n".join(f"# {'x' * 140} {chr(65 + i)}" for i in range(4))

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] in ("p1_s1", "p2_s1", "p3_s1"):
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == "p4_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(4)]

    in_final = False
    batch_queries = []
    call_queries = []
    real_apply = Checkpoints.apply_final_redaction

    def tracked_apply(self, *args, **kw):
        nonlocal in_final
        in_final = True
        try:
            return real_apply(self, *args, **kw)
        finally:
            in_final = False

    def before_cursor_execute(conn, cursor, statement, params, context, executemany):
        if in_final and "SELECT" in statement:
            if "zone_a_migration_batches" in statement:
                batch_queries.append(statement)
            if "zone_a_migration_calls" in statement:
                call_queries.append(statement)

    event.listen(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Checkpoints, "apply_final_redaction", tracked_apply)
            task, _ = mixed(env, "PASS", text=text, transform=transform)
    finally:
        event.remove(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    assert task["stage"] == "verify_warning"
    extract_receipts = [r for r in receipts(env) if r["stage"] == "extract"]
    assert len(extract_receipts) == 4
    assert all("hiddenmark" not in json.dumps(r, ensure_ascii=False) for r in extract_receipts)
    assert len(batch_queries) == 1
    assert len(call_queries) == 1


def test_cross_piece_late_revocation_reverts_claims_votes_and_allows_sibling_reaudit(env):
    env[1].zone_a_max_batch_bytes = 340
    text = "# Alpha\n# Beta\n# Gamma\n" + "g" * 160 + "\n# " + "d" * 200

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Shared scope?",
                    impact="Check scope",
                    left_line=2,
                    right_line=3,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] in (B, C) and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if payload["sources"][0]["id"] in (B, C):
                b_targets = [t for t in payload["targets"] if t["source_id"] == B]
                c_targets = [t for t in payload["targets"] if t["source_id"] == C]
                answer["patches"] = [
                    dict(
                        source_id=B,
                        target_ids=[t["id"] for t in b_targets],
                        replace_mentions=[
                            dict(
                                mention_id=b_targets[0]["writable_mentions"][0],
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim="revoked replacement beta",
                                ),
                            )
                        ],
                    ),
                    dict(
                        source_id=C,
                        target_ids=[t["id"] for t in c_targets],
                        add_questions=[
                            dict(
                                category="condition",
                                question="Which hiddenmark applies?",
                                impact="Scope check",
                                left_line=3,
                                right_line=4,
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(5)]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in called(env, "audit_repair").get(MODELS[1], set())
    assert A in called(env, "audit_repair_redacted").get(MODELS[1], set())
    assert len(sa["repair"]["unresolved_targets"]) == 2
    assert all(m["summary_claim"] != "revoked replacement beta" for m in sa["mentions_full"])
    assert any(m["start_line"] == 2 and m["summary_claim"] == "# Beta" for m in sa["mentions_full"])
    cross_reqs = [p for s, _, p in env[2].requests if s.startswith("cross_piece_audit")]
    assert cross_reqs
    assert "revoked replacement beta" not in json.dumps(cross_reqs, ensure_ascii=False)
    assert all(m["start_line"] not in (2, 3, 4) for m in audit["verified_mentions"])


@pytest.mark.parametrize(
    ("source_text", "predicate", "expected_stage"),
    [
        ("x = col12.", "x = col12", "verify_warning"),
        ("x = db.table", "x = db", "verify_warning"),
        ("x = 10_000", "x = 10", "verify_warning"),
        ("x = 0xFF", "x = 0", "verify_warning"),
        ("1.25 < x", ".25 < x", "verify_warning"),
        ("1e-3 < x", "3 < x", "verify_warning"),
        ("1e-3 < x", "-3 < x", "verify_warning"),
        ("-10 < x", "10 < x", "verify_warning"),
        ("x = 1.25", "x = 1.", "verify_warning"),
        ("x = 1.e-3", "x = 1.e", "verify_warning"),
        ("x = db", "x = db", "staged_candidate"),
    ],
)
def test_frozen_replacement_v1_warehouse_predicate_grounding_resumes(
    env, monkeypatch, source_text, predicate, expected_stage
):
    warehouse_project(env)
    text = f"# {source_text}"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(
                    term="sales",
                    summary="rule",
                    lines=[1, 1],
                    proposed_predicate=predicate,
                )
            ]

    def timeout_second_verifier(stage, model, payload):
        if stage == "audit_w1" and model == MODELS[2]:
            raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(
            env, "PASS", text=text, respond=timeout_second_verifier, transform=transform
        )
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="audit_w1", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("diagnostic", None)
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )

    def resume_call(**kw):
        if kw["stage"].startswith("cross_piece_audit"):
            return dict(verdict="PASS", defects=[])
        return dict(
            verdicts=[
                dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in s.get("own_inventory", [])
                    ],
                    defects=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )

    env[2].call_semantic_stage = resume_call
    resumed, audit = resume(env, task)
    assert resumed["stage"] == expected_stage and audit is not None
    candidate = audit["candidates"][0]
    if expected_stage == "verify_warning":
        assert candidate.get("physical_mapping_blocked") is True
        assert "proposed_predicate" not in candidate
        assert not audit["verified_mentions"]
    else:
        assert candidate.get("proposed_predicate") == predicate
        assert audit["verified_mentions"]


@pytest.mark.parametrize("stop_after_left", [False, True])
def test_retry_window_overflow_preserves_restrictions_on_restart(env, monkeypatch, stop_after_left):
    from semantica_agent.modules.documents import semantic_migration as sm
    from semantica_agent.modules.documents.semantic_extraction import REDACTED_MAPPING

    short = "foo"
    hint = " ".join([short] * 40)
    r1_sent = False

    def transform(stage, model, payload, answer):
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote["repair_hints"] = [hint]

    def respond(stage, model, payload):
        nonlocal r1_sent
        if stage == "repair" and not payload["execution"]["path"] and not r1_sent:
            r1_sent = True
            return dict(
                patches=[
                    dict(
                        source_id=B,
                        target_ids=["missing_target"],
                        add_candidates=[
                            dict(term="item", summary="item", lines=[2, 2], proposed_column=short)
                        ],
                    )
                ]
            )
        return None

    real_request = sm._request

    def tight_request(model, kind, payload, **kw):
        params, digest, check = real_request(model, kind, payload, **kw)
        if (
            kind == "repair"
            and kw.get("execution", {}).get("root") == "1:repair"
            and not kw["execution"].get("path")
            and REDACTED_MAPPING in json.dumps(payload, ensure_ascii=False)
        ):
            raise sm.DualModelCallError(
                stage="repair",
                code="MODEL_WINDOW_EXCEEDED",
                message="expanded retry exceeds window",
            )
        return params, digest, check

    retry_node = Checkpoints._retry_node

    def stop_on_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(sm, "_request", tight_request)
        if stop_after_left:
            real_invoke = Checkpoints.invoke_node

            def stop_before_right(self, *args, **kw):
                node_call = next((a for a in args if hasattr(a, "node")), kw.get("node_call"))
                if (
                    node_call
                    and node_call.node.stage_family == "repair"
                    and node_call.node.path == "R"
                ):
                    raise Superseded
                return real_invoke(self, *args, **kw)

            patch.setattr(Checkpoints, "invoke_node", stop_before_right)
        else:
            patch.setattr(Checkpoints, "_retry_node", stop_on_retry)
        task, audit = mixed(env, "PASS", respond=respond, transform=transform)
    assert audit is None
    env[2].requests.clear()
    with monkeypatch.context() as patch:
        patch.setattr(sm, "_request", tight_request)
        resumed, audit = resume(env, task)
    assert resumed["stage"] == "verify_warning" and audit is not None
    assert B in audit["semantic_audit"]["repair"]["blocking_sources"]
    assert "foo" not in str((audit, receipts(env), generated_payload(env, resumed)))
    if not stop_after_left:
        left_reqs = [
            p for s, _, p in env[2].requests if s == "repair" and p["execution"]["path"] == "L"
        ]
        assert left_reqs and "foo" not in json.dumps(left_reqs, ensure_ascii=False)
        assert REDACTED_MAPPING in json.dumps(left_reqs, ensure_ascii=False)


def test_partial_late_revocation_on_multi_component_source_reaudits_without_keyerror(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# Beta\n" + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][1]["claims"][0]["lines"] = [2, 2]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Initial scope?",
                    impact="Check scope",
                    left_line=2,
                    right_line=3,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(code="UNSUPPORTED_CLAIM", claim_id="m1"),
                            dict(
                                code="UNRESOLVED_REFERENCE",
                                evidence=dict(lines=[3, 3]),
                            ),
                        ],
                    )
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if payload["sources"][0]["id"] == B:
                t_claim = next(t for t in payload["targets"] if t["writable_mentions"])
                t_other = next(t for t in payload["targets"] if t["writable_questions"])
                assert not t_other["writable_mentions"]
                answer["patches"] = [
                    dict(
                        source_id=B,
                        target_ids=[t_claim["id"]],
                        replace_mentions=[
                            dict(
                                mention_id=t_claim["writable_mentions"][0],
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim="surviving replacement beta",
                                ),
                            )
                        ],
                    ),
                    dict(
                        source_id=B,
                        target_ids=[t_other["id"]],
                        replace_questions=[
                            dict(
                                question_id=t_other["writable_questions"][0],
                                value=dict(
                                    category="condition",
                                    question="Which hiddenmark applies?",
                                    impact="Scope check",
                                    left_line=2,
                                    right_line=3,
                                ),
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(4)]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in called(env, "audit_repair_redacted").get(MODELS[1], set())
    assert B in sa["repair"]["blocking_sources"]
    assert len(sa["repair"]["unresolved_targets"]) == 1
    assert any(m["summary_claim"] == "surviving replacement beta" for m in sa["mentions_full"])
    assert all(m["start_line"] not in (2, 3) for m in audit["verified_mentions"])


def test_late_reaudit_cannot_promote_rejected_round1_repair(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which hiddenmark applies?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair" and payload["sources"][0]["id"] == "p2_s1":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith("audit_repair_w") and model == MODELS[1]:
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in called(env, "audit_repair_redacted").get(MODELS[1], set())
    assert all(m["start_line"] != 2 for m in audit["verified_mentions"])
    assert B in sa["defects_by_source"]
    assert any(d["code"] == "UNSUPPORTED_CLAIM" for d in sa["defects_by_source"][B])
    assert sa["verifier_verdicts"]["verifier_1"][B]["verdict"] == "FAIL_REPAIRABLE"


def test_partial_claim_component_revocation_with_stale_vote_reaudits_without_crash(env):
    env[1].zone_a_max_batch_bytes = 320
    text = "# Alpha\n# Beta\nmiddle beta\n" + "b" * 140 + "\n# " + "c" * 180

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][1]["claims"] = [
                dict(lines=[2, 2], term="sales", type="definition", claim="claim one"),
                dict(lines=[4, 4], term="cost", type="definition", claim="claim two"),
            ]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Initial scope?",
                    impact="Check scope",
                    left_line=2,
                    right_line=3,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(
                                code="SCOPE_DRIFT",
                                claim_id="m1",
                                evidence=dict(lines=[2, 3]),
                            ),
                            dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[3, 3])),
                            dict(code="UNSUPPORTED_CLAIM", claim_id="m2"),
                        ],
                    )
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if payload["sources"][0]["id"] == B:
                t1 = next(t for t in payload["targets"] if "m1" in t["writable_mentions"])
                tq = next(
                    t
                    for t in payload["targets"]
                    if t["writable_questions"] and not t["writable_mentions"]
                )
                t2 = next(t for t in payload["targets"] if "m2" in t["writable_mentions"])
                answer["patches"] = [
                    dict(
                        source_id=B,
                        target_ids=[t1["id"], tq["id"]],
                        replace_mentions=[
                            dict(
                                mention_id="m1",
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim="revoked claim one",
                                ),
                            )
                        ],
                        replace_questions=[
                            dict(
                                question_id=tq["writable_questions"][0],
                                value=dict(
                                    category="condition",
                                    question="Which hiddenmark?",
                                    impact="Scope check",
                                    left_line=2,
                                    right_line=3,
                                ),
                            )
                        ],
                    ),
                    dict(
                        source_id=B,
                        target_ids=[t2["id"]],
                        replace_mentions=[
                            dict(
                                mention_id="m2",
                                value=dict(
                                    lines=[4, 4],
                                    term="cost",
                                    type="definition",
                                    claim="surviving claim two",
                                ),
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(5)]
        if stage.startswith("audit_repair") and "redacted" not in stage:
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote["dispositions"] = [
                        dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1", "m2"])
                    ]
                    if model == MODELS[1]:
                        vote["verdict"] = "FAIL_REPAIRABLE"
                        vote["defects"] = [dict(code="UNSUPPORTED_CLAIM", claim_id="m1")]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in called(env, "audit_repair").get(MODELS[1], set())
    assert B in called(env, "audit_repair_redacted").get(MODELS[1], set())
    assert B in sa["repair"]["blocking_sources"]
    assert any(m["summary_claim"] == "claim one" for m in sa["mentions_full"])
    assert any(m["summary_claim"] == "surviving claim two" for m in sa["mentions_full"])
    assert all(m["summary_claim"] != "revoked claim one" for m in sa["mentions_full"])
    assert all(m["start_line"] not in (2, 3, 4) for m in audit["verified_mentions"])
    final_ids = {m["mention_id"] for m in sa["mentions_full"]}
    for defects in sa["defects_by_source"].values():
        for d in defects:
            if d.get("claim_id") is not None:
                assert d["claim_id"] in final_ids


def test_late_question_rollback_reaudits_coowner_with_repaired_claim(env):
    env[1].zone_a_max_batch_bytes = 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Original shared question?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
        if stage == "repair":
            if any(s["id"] == A for s in payload["sources"]):
                t_a = next(t for t in payload["targets"] if t["source_id"] == A)
                t_b = next(t for t in payload["targets"] if t["source_id"] == B)
                answer["patches"] = [
                    dict(
                        source_id=A,
                        target_ids=[t_a["id"]],
                        replace_questions=[
                            dict(
                                question_id=t_a["writable_questions"][0],
                                value=dict(
                                    category="condition",
                                    question="Which hiddenmark?",
                                    impact="Scope check",
                                    left_line=1,
                                    right_line=2,
                                ),
                            )
                        ],
                    ),
                    dict(
                        source_id=B,
                        target_ids=[t_b["id"]],
                        replace_mentions=[
                            dict(
                                mention_id=t_b["writable_mentions"][0],
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim="repaired beta claim",
                                ),
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith("audit_repair_redacted") and model == MODELS[1]:
            for vote in answer["verdicts"]:
                if vote["source_id"] == B:
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert A in called(env, "audit_repair").get(MODELS[1], set())
    assert B in called(env, "audit_repair").get(MODELS[1], set())
    redacted_reqs = [(m, p) for s, m, p in env[2].requests if s.startswith("audit_repair_redacted")]
    assert {m for m, _ in redacted_reqs} == set(MODELS[1:])
    assert all(B in {s["id"] for s in p["sources"]} for _, p in redacted_reqs)
    assert all(
        "Original shared question?" in json.dumps(p, ensure_ascii=False) for _, p in redacted_reqs
    )
    assert all("repaired beta claim" in json.dumps(p, ensure_ascii=False) for _, p in redacted_reqs)
    assert all(m["start_line"] != 2 for m in audit["verified_mentions"])


def test_cached_patch_replay_validates_outside_task_lock(env, monkeypatch):
    from semantica_agent.modules.documents import semantic_repair as sr

    with monkeypatch.context() as patch:
        stop_before(patch, "audit_repair")
        task, audit = mixed(env, "PASS")
    assert audit is None
    locked_depth = 0
    under_lock = []
    real_lock = Checkpoints.lock
    real_apply = sr.apply_valid_patches

    def tracked_lock(self, session):
        nonlocal locked_depth
        res = real_lock(self, session)
        locked_depth += 1
        orig_close = session.close
        orig_commit = session.commit
        orig_rollback = session.rollback
        released = False

        def release():
            nonlocal locked_depth, released
            if not released:
                released = True
                locked_depth -= 1

        def wrapped_commit():
            try:
                return orig_commit()
            finally:
                release()

        def wrapped_rollback():
            try:
                return orig_rollback()
            finally:
                release()

        def wrapped_close():
            try:
                return orig_close()
            finally:
                release()

        session.commit = wrapped_commit
        session.rollback = wrapped_rollback
        session.close = wrapped_close
        return res

    def tracked_apply(*args, **kw):
        if kw.get("strict"):
            under_lock.append(locked_depth > 0)
        return real_apply(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "lock", tracked_lock)
        patch.setattr(sr, "apply_valid_patches", tracked_apply)
        resumed, audit = resume(env, task)
    assert resumed["stage"] == "staged_candidate" and audit is not None
    assert under_lock and not any(under_lock)


@pytest.mark.parametrize(
    ("source_text", "predicate", "expected_stage"),
    [
        ("x = 10_000", "x = 10", "verify_warning"),
        ("x = 0xFF", "x = 0", "verify_warning"),
        ("1.25 < x", ".25 < x", "verify_warning"),
        ("x = 10.e5", "x = 10", "verify_warning"),
        ("1e-3 < x", "3 < x", "verify_warning"),
        ("1e-3 < x", "-3 < x", "verify_warning"),
        ("-10 < x", "10 < x", "verify_warning"),
        ("x = 1e-3", "x = 1e", "verify_warning"),
        ("x = 1e-3", "x = 1e-", "verify_warning"),
        ("x = 1.25", "x = 1.", "verify_warning"),
        ("x = 1.e-3", "x = 1.e", "verify_warning"),
        ("x = 1.e-3", "x = 1.", "verify_warning"),
        ("x = 1.e-3", "x = 1.e-", "verify_warning"),
        ("x = db.table", "x = db.", "verify_warning"),
        ("tbl.col = 1", ".col = 1", "verify_warning"),
        ("x = 10, y = 20", "x = 10", "staged_candidate"),
        ("(.25 < x)", ".25 < x", "staged_candidate"),
        ("-10 < x", "-10 < x", "staged_candidate"),
        ("1e-3 < x", "1e-3 < x", "staged_candidate"),
        ("x = 1.e-3", "x = 1.e-3", "staged_candidate"),
        ("x = 1.", "x = 1.", "staged_candidate"),
    ],
)
def test_numeric_boundary_predicates_strictly_grounded(env, source_text, predicate, expected_stage):
    warehouse_project(env)
    text = f"# {source_text}"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(term="sales", summary="rule", lines=[1, 1], proposed_predicate=predicate)
            ]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert task["stage"] == expected_stage and audit is not None
    candidate = audit["candidates"][0]
    if expected_stage == "verify_warning":
        assert candidate.get("physical_mapping_blocked") is True
        assert "proposed_predicate" not in candidate
        assert not audit["verified_mentions"]
    else:
        assert candidate.get("proposed_predicate") == predicate
        assert audit["verified_mentions"]


@pytest.mark.parametrize("same_piece", [True, False])
def test_same_piece_and_cross_piece_redaction_invalidate_identically(env, same_piece):
    env[1].zone_a_max_batch_bytes = 2000 if same_piece else 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150
    target = C if same_piece else "p2_s1"

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Shared business question?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == target and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert task["stage"] == "verify_warning"
    assert A in audit["semantic_audit"]["repair"]["blocking_sources"]
    stage_prefix = "audit_repair" if same_piece else "audit_repair_redacted"
    assert B in called(env, stage_prefix).get(MODELS[1], set())
    assert B in called(env, stage_prefix).get(MODELS[2], set())
    assert all(m["start_line"] != 1 for m in audit["verified_mentions"])
    assert not audit["business_questions"]
    assert not generated_payload(env, task)["business_questions"]
    assert audit["requires_human_review"] is False


@pytest.mark.parametrize("same_piece", [True, False])
def test_redaction_question_removal_reaudits_coowner_and_blocks_on_rejection(env, same_piece):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    env[1].zone_a_max_batch_bytes = 2000 if same_piece else 256
    text = "# Alpha\n# " + "b" * 150 + "\n# " + "c" * 150
    target = C if same_piece else "p2_s1"
    reaudit_prefix = "audit_repair" if same_piece else "audit_repair_redacted"
    saw_questions = []

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Shared business question?",
                    impact="Scope check",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == target and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith(reaudit_prefix) and (same_piece or "redacted" in stage):
            if any(s["id"] == B for s in payload["sources"]):
                saw_questions.append(payload.get("questions", []))
                if model == MODELS[1]:
                    for vote in answer["verdicts"]:
                        if vote["source_id"] == B:
                            vote.update(
                                verdict="FAIL_REPAIRABLE",
                                defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                            )

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert task["stage"] == "verify_warning"
    assert len(saw_questions) >= 2
    assert all(not qs for qs in saw_questions)
    assert all(m["start_line"] not in (1, 2) for m in audit["verified_mentions"])
    assert not audit["business_questions"]
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line not in (1, 2) for r in rows)


@pytest.mark.parametrize("mode", ["extract", "repair", "repair_substring"])
def test_literal_redacted_placeholder_blocked_without_other_restrictions(env, mode):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    placeholder = (
        "rule uses [redacted mapping] daily" if mode == "repair_substring" else "[redacted mapping]"
    )

    def transform(stage, model, payload, answer):
        if mode == "extract" and stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = placeholder
        if mode == "extract" and stage == "audit_w1":
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])
        if mode != "extract" and stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch["replace_mentions"][0]["value"]["claim"] = placeholder

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning"
    blocked_line = 1 if mode == "extract" else 2
    assert all(m["start_line"] != blocked_line for m in audit["verified_mentions"])
    assert "[redacted mapping]" not in json.dumps(audit["verified_mentions"])
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all("[redacted mapping]" not in r.summary_claim for r in rows)


def test_partial_repair_drops_resolved_evidence_only_defect(env):
    text = "# Alpha\n# Beta\nline two\nline three"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [
                dict(term="beta1", type="definition", claim="first rule", lines=[2, 2]),
                dict(term="beta2", type="definition", claim="second rule", lines=[3, 4]),
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(
                                code="UNSUPPORTED_CLAIM",
                                evidence=dict(lines=[2, 2]),
                                detail="first unsupported",
                            ),
                            dict(
                                code="SCOPE_DRIFT",
                                evidence=dict(lines=[3, 4]),
                                detail="second drifted",
                            ),
                        ],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            target_by_line = {t["evidence"][0]["lines"][0]: t["id"] for t in payload["targets"]}
            mention_by_line = {m["lines"][0]: m["id"] for m in payload["current"]["mentions"]}
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[target_by_line[2]],
                    replace_mentions=[
                        dict(
                            mention_id=mention_by_line[2],
                            value=dict(
                                term="beta1",
                                type="definition",
                                claim="fixed first rule",
                                lines=[2, 2],
                            ),
                        )
                    ],
                ),
                dict(
                    source_id=B,
                    target_ids=[target_by_line[3]],
                    replace_mentions=[
                        dict(
                            mention_id=mention_by_line[3],
                            value=dict(
                                term="beta2",
                                type="definition",
                                claim="second rule",
                                lines=[3, 4],
                            ),
                        )
                    ],
                ),
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["component_count"] == 2
    assert sa["repair"]["successful_components"] == 1
    assert len(sa["repair"]["unresolved_targets"]) == 1
    b_codes = [d["code"] for d in sa["defects_by_source"][B]]
    diff_codes = [d["code"] for d in audit["verification_diffs"] if d.get("source_id") == B]
    assert b_codes == ["SCOPE_DRIFT"]
    assert diff_codes == ["SCOPE_DRIFT"]


def test_frozen_replacement_v1_warehouse_cross_piece_secret_resumes_and_scrubs(env, monkeypatch):
    warehouse_project(env)
    env[1].zone_a_max_batch_bytes = 256
    text = "# " + "a" * 250 + "\n# Beta\n# Gamma"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            if answer["sources"][0]["source_id"] == A:
                answer["sources"][0]["candidates"] = [hidden_candidate(1)]
            else:
                answer["questions"] = [
                    dict(
                        category="condition",
                        question="Does hiddenmark apply?",
                        impact="Verify hiddenmark scope",
                        left_line=2,
                        right_line=3,
                    )
                ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    def timeout_piece2_v2(stage, model, payload):
        if stage == "audit_w1" and model == MODELS[2] and payload["sources"][0]["id"] == "p2_s1":
            raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", text=text, respond=timeout_piece2_v2, transform=transform)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="audit_w1", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("diagnostic", None)
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )

    def resume_call(**kw):
        if kw["stage"].startswith("cross_piece_audit"):
            return dict(verdict="PASS", defects=[])
        return dict(
            verdicts=[
                dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in s.get("own_inventory", [])
                    ],
                    defects=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )

    env[2].call_semantic_stage = resume_call
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "verify_warning" and audit is not None
    assert not audit["business_questions"]
    assert not generated_payload(env, resumed)["business_questions"]
    assert "hiddenmark" not in json.dumps(audit)
    assert "hiddenmark" not in str(receipts(env))


@pytest.mark.parametrize(
    "tamper",
    [
        "clear",
        "empty_list",
        "wrong_digest",
        "receipt_list",
        "strip_checkpoint",
        "unchanged_audit_ledger",
        "delete_audit_receipt",
    ],
)
def test_final_redaction_fails_closed_when_ledger_entry_missing(env, monkeypatch, tamper):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    env[1].zone_a_max_batch_bytes = 200
    text = "\n".join(f"# {'x' * 140} {chr(65 + i)}" for i in range(2))

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == "p1_s1":
            answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            answer["patches"][0]["add_candidates"] = [hidden_candidate(2)]

    real_apply = Checkpoints.apply_final_redaction

    def tamper_before_apply(self, session=None):
        target_session = session
        if target_session is not None:
            if tamper == "delete_audit_receipt":
                audit_call = target_session.scalars(
                    select(ZoneAMigrationCall).filter_by(
                        task_id=self.task_id, stage="audit_w1", batch_number=1
                    )
                ).first()
                target_session.delete(audit_call)
            elif tamper in ("receipt_list", "strip_checkpoint"):
                extract_call = target_session.scalars(
                    select(ZoneAMigrationCall).filter_by(
                        task_id=self.task_id, stage="extract", batch_number=1
                    )
                ).one()
                if tamper == "receipt_list":
                    extract_call.response_json = "[]"
                else:
                    data = json.loads(extract_call.response_json)
                    data.pop("_checkpoint", None)
                    extract_call.response_json = json.dumps(data)
            else:
                batch = target_session.get(ZoneAMigrationBatch, (self.task_id, 1))
                ledger = json.loads(batch.verified_json)
                entries = ledger["_restriction_ledger"]
                if tamper == "clear":
                    entries.clear()
                elif tamper == "unchanged_audit_ledger":
                    audit_call = target_session.scalars(
                        select(ZoneAMigrationCall).filter_by(
                            task_id=self.task_id, stage="audit_w1", batch_number=1
                        )
                    ).first()
                    entries[audit_call.call_id] = []
                else:
                    extract_call = target_session.scalars(
                        select(ZoneAMigrationCall).filter_by(
                            task_id=self.task_id, stage="extract", batch_number=1
                        )
                    ).one()
                    if tamper == "empty_list":
                        entries[extract_call.call_id] = []
                    else:
                        entries[extract_call.call_id][5] = "0" * 64
                batch.verified_json = json.dumps(ledger)
            target_session.flush()
        return real_apply(self, session)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "apply_final_redaction", tamper_before_apply)
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["stage"] == "failed"
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert task["failure_stage"] == "redact"
    assert task["outstanding_call_id"] is None
    with Session(env[0].app.state.engine) as db:
        from semantica_agent.modules.documents.models import ZoneAConceptMention

        persisted = db.get(ZoneAMigrationTask, task["task_id"])
        assert persisted.status == "failed" and persisted.stage == "failed"
        assert persisted.error_code == "CHECKPOINT_INCOMPLETE"
        assert persisted.verification_payload_json is None
        assert not db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="extract", batch_number=1)
        ).one()
        assert "hiddenmark" in row.response_json


def test_same_repair_response_redacted_claim_never_enters_verified_mentions(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    def transform(stage, model, payload, answer):
        if stage == "repair":
            for patch in answer["patches"]:
                if patch["source_id"] == B:
                    patch["replace_mentions"][0]["value"]["claim"] = "hiddenmark"
                if patch["source_id"] == D:
                    patch["add_candidates"] = [hidden_candidate(4)]

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning"
    assert set(audit["semantic_audit"]["repair"]["blocking_sources"]) == {B, D}
    assert all(m["start_line"] not in (2, 4) for m in audit["verified_mentions"])
    assert "[redacted mapping]" not in json.dumps(audit["verified_mentions"])
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all("[redacted mapping]" not in r.summary_claim for r in rows)


def test_earlier_piece_restriction_blocks_later_piece_redacted_claim_and_question(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    env[1].zone_a_max_batch_bytes = 256
    text = "# " + "a" * 250 + "\n# Beta\n# Gamma"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            if answer["sources"][0]["source_id"] == A:
                answer["sources"][0]["candidates"] = [hidden_candidate(1)]
            else:
                answer["sources"][0]["claims"][0]["claim"] = "hiddenmark"
                answer["questions"] = [
                    dict(
                        category="condition",
                        question="Shared later question?",
                        impact="Scope check",
                        left_line=2,
                        right_line=3,
                    )
                ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert task["stage"] == "verify_warning"
    assert any(
        m["start_line"] == 2 and m["summary_claim"] == "[redacted mapping]"
        for m in audit["semantic_audit"]["mentions_full"]
    )
    assert all(m["start_line"] not in (1, 2) for m in audit["verified_mentions"])
    assert "[redacted mapping]" not in json.dumps(audit["verified_mentions"])
    assert not audit["business_questions"]
    assert not generated_payload(env, task)["business_questions"]
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all("[redacted mapping]" not in r.summary_claim for r in rows)


@pytest.mark.parametrize("tamper", ["delete_entry", "empty_string"])
def test_damaged_restriction_ledger_fails_closed(env, monkeypatch, tamper):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    calls = 0

    def respond(stage, model, payload):
        nonlocal calls
        if stage == "repair":
            calls += 1
            if calls == 1:
                return dict(patches=[])

    retry_node = Checkpoints._retry_node

    def stop_after_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_retry)
        task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        if tamper == "empty_string":
            batch.verified_json = ""
        else:
            row = db.scalars(
                select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")
            ).one()
            ledger = json.loads(batch.verified_json)
            ledger["_restriction_ledger"].pop(row.call_id)
            batch.verified_json = json.dumps(ledger)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize("forged_clean", [False, True])
def test_corrupted_validation_retry_marked_terminal_fails_closed(env, monkeypatch, forged_clean):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    calls = 0

    def respond(stage, model, payload):
        nonlocal calls
        if stage == "repair":
            calls += 1
            if calls == 1:
                return dict(patches=[])

    retry_node = Checkpoints._retry_node

    def stop_after_retry(self, *args, **kw):
        ok = retry_node(self, *args, **kw)
        if ok:
            raise Superseded
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "_retry_node", stop_after_retry)
        task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="repair", state="failed")).one()
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        if forged_clean:
            for k in ("attempt", "invalid_response_retry_attempt", "error_types"):
                data.pop(k, None)
            row.response_json = json.dumps(data)
            batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
            ledger = json.loads(batch.verified_json)
            ledger["_restriction_ledger"][row.call_id][1] = "terminal"
            ledger["_restriction_ledger"][row.call_id][5] = sha256(
                row.response_json.encode()
            ).hexdigest()
            batch.verified_json = json.dumps(ledger)
        else:
            row.response_json = json.dumps(data)
        db.commit()
    resumed, _ = resume(env, task)
    assert resumed["stage"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


@pytest.mark.parametrize(
    ("where", "impact"),
    [
        ("extract", "[redacted mapping]"),
        ("extract", "tax [redacted mapping]"),
        ("extract", "tax [REDACTED MAPPING]"),
        ("repair", "tax [redacted mapping]"),
    ],
)
def test_embedded_redacted_placeholder_in_question_blocks_staging(env, where, impact):
    text = "# Alpha\n# Beta\nmore"

    def transform(stage, model, payload, answer):
        if where == "extract" and stage == "extract":
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Which rule?",
                    impact=impact,
                    left_line=1,
                    right_line=2,
                )
            ]
        if where == "extract" and stage == "audit_w1":
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])
        if where == "repair" and stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if where == "repair" and stage == "repair":
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in payload["targets"] if t["source_id"] == B],
                    add_questions=[
                        dict(
                            category="condition",
                            question="Which rule?",
                            impact=impact,
                            left_line=2,
                            right_line=3,
                        )
                    ],
                )
            ]

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert task["stage"] == "verify_warning"
    assert task["candidate_manifest_sha256"] is None
    assert not audit["business_questions"]
    assert not generated_payload(env, task)["business_questions"]
    expected_source = A if where == "extract" else B
    assert any(
        d["code"] == "FABRICATED_MAPPING_BLOCKED" and d["source_id"] == expected_source
        for d in audit["verification_diffs"]
    )


@pytest.mark.parametrize("cross_piece", [False, True])
def test_removed_question_only_repair_gets_no_credit_and_stays_unverified(env, cross_piece):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    env[1].zone_a_max_batch_bytes = 256 if cross_piece else 2000
    text = "# Alpha\n# " + "b" * 150 + ("\n# " + "c" * 150 if cross_piece else "")

    def transform(stage, model, payload, answer):
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                elif cross_piece and vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            if any(s["id"] == A for s in payload["sources"]):
                t_a = next(t for t in payload["targets"] if t["source_id"] == A)
                t_b = next(t for t in payload["targets"] if t["source_id"] == B)
                b_claim = "hiddenmark" if cross_piece else "[redacted mapping]"
                answer["patches"] = [
                    dict(
                        source_id=A,
                        target_ids=[t_a["id"]],
                        add_questions=[
                            dict(
                                category="condition",
                                question="Which scope applies?",
                                impact="Clarify rule scope",
                                left_line=1,
                                right_line=2,
                            )
                        ],
                    ),
                    dict(
                        source_id=B,
                        target_ids=[t_b["id"]],
                        replace_mentions=[
                            dict(
                                mention_id=t_b["writable_mentions"][0],
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim=b_claim,
                                ),
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(3)]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["unresolved_targets"]
    assert sa["repair"]["successful_components"] < sa["repair"]["component_count"]
    assert B in sa["repair"]["blocking_sources"]
    assert not any(
        d["code"] == "FABRICATED_MAPPING_BLOCKED" and d["source_id"] == A
        for d in audit["verification_diffs"]
    )
    assert all(m["start_line"] not in (1, 2) for m in audit["verified_mentions"])
    assert not audit["business_questions"]
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line not in (1, 2) for r in rows)


def test_frozen_replacement_v1_knowledge_only_raw_token_substring_resumes(env, monkeypatch):
    text = "# Rule x = 12\n# Beta"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["candidates"] = [
                dict(term="sales", summary="rule", lines=[1, 1], proposed_predicate="x = 1")
            ]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Does rule apply?",
                    impact="Check scope",
                    left_line=1,
                    right_line=2,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    def timeout_v2(stage, model, payload):
        if stage == "audit_w1" and model == MODELS[2]:
            raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", text=text, respond=timeout_v2, transform=transform)
    assert audit is None and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(stage="audit_w1", state="unknown")
        ).one()
        cid = row.call_id
        data = json.loads(row.response_json)
        data["kind"] = "terminal"
        data.pop("diagnostic", None)
        row.response_json = json.dumps(data)
        db.commit()
    assert (
        env[0]
        .post(
            ZONE + "/migration-tasks/" + task["task_id"] + "/retry",
            params=dict(reconciled_call_id=cid),
        )
        .status_code
        == 200
    )
    calls = 0

    def resume_call(**kw):
        nonlocal calls
        calls += 1
        return dict(
            verdicts=[
                dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in s.get("own_inventory", [])
                    ],
                    defects=[],
                )
                for s in kw["payload"]["sources"]
            ]
        )

    env[2].call_semantic_stage = resume_call
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "verify_warning" and audit is not None
    assert calls == 1
    assert not audit["business_questions"]


def test_question_cancellation_stays_noop_when_coowner_redacted(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    text = "# Alpha\n# Beta"
    shared = dict(
        category="condition",
        question="Which scope applies?",
        impact="Scope check",
        left_line=1,
        right_line=2,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_a = next(t for t in payload["targets"] if t["source_id"] == A)
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=A,
                    target_ids=[t_a["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_a["writable_mentions"][0],
                            value=dict(
                                lines=[1, 1],
                                term="sales",
                                type="definition",
                                claim="[redacted mapping]",
                            ),
                        )
                    ],
                ),
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    remove_questions=[t_b["writable_questions"][0]],
                    add_questions=[shared],
                ),
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["unresolved_targets"]
    assert sa["repair"]["successful_components"] < sa["repair"]["component_count"]
    assert all(m["start_line"] not in (1, 2) for m in audit["verified_mentions"])
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line not in (1, 2) for r in rows)


@pytest.mark.parametrize("cross_piece", [False, True])
def test_cascading_redaction_revokes_downstream_question_repair(env, cross_piece):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    env[1].zone_a_max_batch_bytes = 320 if cross_piece else 2000
    text = "# Alpha\n# Beta\nscope note\n# Gamma" + (
        "\n" + "g" * 180 + "\n# " + "d" * 200 if cross_piece else ""
    )

    def transform(stage, model, payload, answer):
        if stage == "extract" and answer["sources"][0]["source_id"] == A:
            answer["sources"][1]["claims"] = [
                dict(lines=[2, 2], term="sales", type="definition", claim="hiddenmark")
            ]
            answer["questions"] = [
                dict(
                    category="condition",
                    question="Original AB?",
                    impact="Scope AB",
                    left_line=1,
                    right_line=3,
                )
            ]
        if stage == "audit_w1":
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(
                                code="UNSUPPORTED_CLAIM",
                                claim_id="m1",
                                evidence=dict(lines=[2, 3]),
                            ),
                            dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[3, 3])),
                        ],
                    )
                elif vote["source_id"] == C and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                elif cross_piece and vote["source_id"] == "p2_s1" and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="m1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            if any(s["id"] == A for s in payload["sources"]):
                t_a = next(t for t in payload["targets"] if t["source_id"] == A)
                t_b = [t for t in payload["targets"] if t["source_id"] == B]
                t_c = next(t for t in payload["targets"] if t["source_id"] == C)
                b_q = next(q for t in t_b for q in t["writable_questions"])
                b_m = next(m for t in t_b for m in t["writable_mentions"])
                a_patch = dict(
                    source_id=A,
                    target_ids=[t_a["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_a["writable_mentions"][0],
                            value=dict(
                                lines=[1, 1],
                                term="sales",
                                type="definition",
                                claim="hiddenmark" if cross_piece else "[redacted mapping]",
                            ),
                        )
                    ],
                )
                if not cross_piece:
                    a_patch["add_candidates"] = [hidden_candidate(1)]
                answer["patches"] = [
                    a_patch,
                    dict(
                        source_id=B,
                        target_ids=[t["id"] for t in t_b],
                        replace_mentions=[
                            dict(
                                mention_id=b_m,
                                value=dict(
                                    lines=[2, 2],
                                    term="sales",
                                    type="definition",
                                    claim="clean beta",
                                ),
                            )
                        ],
                        replace_questions=[
                            dict(
                                question_id=b_q,
                                value=dict(
                                    category="condition",
                                    question="Updated AB?",
                                    impact="Scope AB updated",
                                    left_line=1,
                                    right_line=3,
                                ),
                            )
                        ],
                    ),
                    dict(
                        source_id=C,
                        target_ids=[t_c["id"]],
                        add_questions=[
                            dict(
                                category="condition",
                                question="Shared BC?",
                                impact="Scope BC",
                                left_line=2,
                                right_line=4,
                            )
                        ],
                    ),
                ]
            else:
                answer["patches"][0]["add_candidates"] = [hidden_candidate(6)]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert B in sa["repair"]["blocking_sources"]
    assert len(sa["repair"]["unresolved_targets"]) >= 3
    assert all(m["start_line"] not in (1, 2, 3, 4) for m in audit["verified_mentions"])
    assert not audit["business_questions"]
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line not in (1, 2, 3, 4) for r in rows)


def test_redacted_question_cancellation_gets_no_repair_credit(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    shared = dict(
        category="condition",
        question="Which hiddenmark applies?",
        impact="Scope check",
        left_line=2,
        right_line=4,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] in (B, D) and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            t_d = next(t for t in payload["targets"] if t["source_id"] == D)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    remove_questions=[t_b["writable_questions"][0]],
                ),
                dict(
                    source_id=D,
                    target_ids=[t_d["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_d["writable_mentions"][0],
                            value=dict(
                                lines=[4, 4],
                                term="sales",
                                type="definition",
                                claim="fixed delta",
                            ),
                        )
                    ],
                    add_candidates=[hidden_candidate(4)],
                    add_questions=[shared],
                ),
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["successful_components"] == 0
    assert len(sa["repair"]["unresolved_targets"]) == 2
    assert {m["start_line"] for m in audit["verified_mentions"]} == {1, 3}
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert {r.start_line for r in rows} == {1, 3}


def test_duplicate_claim_does_not_satisfy_missing_obligation(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    def transform(stage, model, payload, answer):
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                        defects=[],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    add_mentions=[
                        dict(lines=[2, 2], term="sales", type="definition", claim="# Beta")
                    ],
                )
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["successful_components"] == 0
    assert len(sa["repair"]["unresolved_targets"]) == 1
    assert all(m["start_line"] != 2 for m in audit["verified_mentions"])
    assert len([m for m in sa["mentions_full"] if m["start_line"] == 2]) == 1
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line != 2 for r in rows)


@pytest.mark.parametrize("corrupt", ["empty_list", "explicit_null"])
def test_malformed_ledger_during_inflight_call_persists_failure_without_sent_call(env, corrupt):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    saved_verified = {}
    tampered = False

    def transform(stage, model, payload, answer):
        nonlocal tampered
        if stage == "repair" and not tampered:
            tampered = True
            with Session(env[0].app.state.engine) as db:
                batch = db.scalars(select(ZoneAMigrationBatch).filter_by(number=1)).one()
                saved_verified["json"] = batch.verified_json
                ledger = json.loads(batch.verified_json)
                ledger["_restriction_ledger"] = [] if corrupt == "empty_list" else None
                batch.verified_json = json.dumps(ledger)
                db.commit()

    task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["stage"] == "failed"
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert task["outstanding_call_id"] is None
    with Session(env[0].app.state.engine) as db:
        persisted = db.get(ZoneAMigrationTask, task["task_id"])
        assert persisted.status == "failed" and persisted.stage == "failed"
        assert persisted.error_code == "CHECKPOINT_INCOMPLETE"
        sent = db.scalars(
            select(ZoneAMigrationCall).filter_by(task_id=task["task_id"], state="sent")
        ).all()
        assert not sent
        failed_repair = db.scalars(
            select(ZoneAMigrationCall).filter_by(
                task_id=task["task_id"], stage="repair", state="failed"
            )
        ).one()
        marker = json.loads(failed_repair.response_json)
        assert marker["kind"] == "terminal" and marker["reason"] == "CHECKPOINT_INCOMPLETE"
        assert isinstance(marker["accounting"], dict)
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        batch.verified_json = saved_verified["json"]
        db.commit()
    assert env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/retry").status_code == 200
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "staged_candidate" and audit is not None


def test_cleared_ledger_without_redaction_blocks_candidate_staging(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention, ZoneAMigrationBatch

    cleared = False

    def transform(stage, model, payload, answer):
        nonlocal cleared
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])
            if stage == "audit_w2" and model == MODELS[2] and not cleared:
                cleared = True
                with Session(env[0].app.state.engine) as db:
                    batch = db.scalars(select(ZoneAMigrationBatch).filter_by(number=1)).one()
                    batch.verified_json = json.dumps({"_restriction_ledger": {}})
                    db.commit()

    task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["stage"] == "failed"
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert task["failure_stage"] == "redact"
    assert task["candidate_manifest_sha256"] is None
    with Session(env[0].app.state.engine) as db:
        assert not db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()


def test_redacted_question_replacement_cancellation_gets_no_repair_credit(env):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    shared = dict(
        category="condition",
        question="Which hiddenmark applies?",
        impact="Scope check",
        left_line=2,
        right_line=4,
    )
    other_q = dict(
        category="formula",
        question="Which formula?",
        impact="Formula check",
        left_line=3,
        right_line=4,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared, other_q]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] in (B, D) and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            t_d = next(t for t in payload["targets"] if t["source_id"] == D)
            by_cat = {q["category"]: q["id"] for q in payload["current"]["questions"]}
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    remove_questions=[by_cat["condition"]],
                ),
                dict(
                    source_id=D,
                    target_ids=[t_d["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_d["writable_mentions"][0],
                            value=dict(
                                lines=[4, 4],
                                term="sales",
                                type="definition",
                                claim="fixed delta",
                            ),
                        )
                    ],
                    add_candidates=[hidden_candidate(4)],
                    replace_questions=[dict(question_id=by_cat["formula"], value=shared)],
                ),
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["successful_components"] == 0
    assert len(sa["repair"]["unresolved_targets"]) == 2
    assert {m["start_line"] for m in audit["verified_mentions"]} == {1, 3}
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert {r.start_line for r in rows} == {1, 3}


@pytest.mark.parametrize("reverse_order", [False, True])
def test_duplicate_claim_with_concurrent_remove_readd_is_order_independent(env, reverse_order):
    from semantica_agent.modules.documents.models import ZoneAConceptMention

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["unresolved_reason"] = "unclear ref"
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                        defects=[],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            targets = payload["targets"]
            t_miss = next(t for t in targets if "MISSING_OBLIGATION" in t["codes"])
            t_unres = next(t for t in targets if "UNRESOLVED_REFERENCE" in t["codes"])
            orig_claim = dict(lines=[2, 2], term="sales", type="definition", claim="# Beta")
            p_miss = dict(
                source_id=B,
                target_ids=[t_miss["id"]],
                add_mentions=[orig_claim],
            )
            p_unres = dict(
                source_id=B,
                target_ids=[t_unres["id"]],
                resolution="EXTRACTED",
                remove_mentions=[t_unres["writable_mentions"][0]],
                add_mentions=[orig_claim],
            )
            answer["patches"] = [p_unres, p_miss] if reverse_order else [p_miss, p_unres]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    sa = audit["semantic_audit"]
    assert task["stage"] == "verify_warning"
    assert sa["repair"]["successful_components"] == 0
    assert len(sa["repair"]["unresolved_targets"]) == 2
    assert all(m["start_line"] != 2 for m in audit["verified_mentions"])
    assert len([m for m in sa["mentions_full"] if m["start_line"] == 2]) == 1
    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAConceptMention).filter_by(version_id=task["version_id"])
        ).all()
        assert all(r.start_line != 2 for r in rows)


def test_ledger_failure_preserves_physical_blockers_and_blocks_recovery(env):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    saved_verified = {}
    tampered = False

    def transform(stage, model, payload, answer):
        nonlocal tampered
        if stage == "repair" and not tampered:
            tampered = True
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    add_candidates=[hidden_candidate(2)],
                )
            ]
            with Session(env[0].app.state.engine) as db:
                batch = db.scalars(select(ZoneAMigrationBatch).filter_by(number=1)).one()
                saved_verified["json"] = batch.verified_json
                ledger = json.loads(batch.verified_json)
                ledger["_restriction_ledger"] = []
                batch.verified_json = json.dumps(ledger)
                db.commit()

    task, audit = mixed(env, "PASS", transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["error_code"] == "CHECKPOINT_INCOMPLETE"
    with Session(env[0].app.state.engine) as db:
        sent = db.scalars(
            select(ZoneAMigrationCall).filter_by(task_id=task["task_id"], state="sent")
        ).all()
        assert not sent
        failed_repair = db.scalars(
            select(ZoneAMigrationCall).filter_by(
                task_id=task["task_id"], stage="repair", state="failed"
            )
        ).one()
        marker = json.loads(failed_repair.response_json)
        assert marker["kind"] == "terminal"
        assert marker["_blocked_sources"] == [B]
        assert marker["_redaction_tokens"]
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        batch.verified_json = saved_verified["json"]
        db.commit()
    assert env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/retry").status_code == 200
    before_calls = len(env[2].requests)
    resumed, audit = resume(env, task)
    assert audit is None
    assert resumed["status"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert len(env[2].requests) == before_calls


def test_ledger_failure_preserves_usage_overrun_and_blocks_retry(env):
    from semantica_agent.modules.documents.migrator import DualModelCallError
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    saved_verified = {}
    tripped = False

    def respond(stage, model, payload):
        nonlocal tripped
        if stage == "repair" and not tripped:
            tripped = True
            with Session(env[0].app.state.engine) as db:
                batch = db.scalars(select(ZoneAMigrationBatch).filter_by(number=1)).one()
                saved_verified["json"] = batch.verified_json
                ledger = json.loads(batch.verified_json)
                ledger["_restriction_ledger"] = []
                batch.verified_json = json.dumps(ledger)
                db.commit()
            raise DualModelCallError(stage="repair", code="MODEL_USAGE_OVERRUN", message="overrun")
        return None

    task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    assert task["status"] == "failed" and task["error_code"] == "CHECKPOINT_INCOMPLETE"
    with Session(env[0].app.state.engine) as db:
        sent = db.scalars(
            select(ZoneAMigrationCall).filter_by(task_id=task["task_id"], state="sent")
        ).all()
        assert not sent
        failed_repair = db.scalars(
            select(ZoneAMigrationCall).filter_by(
                task_id=task["task_id"], stage="repair", state="failed"
            )
        ).one()
        assert failed_repair.error_code == "MODEL_USAGE_OVERRUN"
        marker = json.loads(failed_repair.response_json)
        assert marker["kind"] == "terminal" and marker["reason"] == "MODEL_USAGE_OVERRUN"
        batch = db.get(ZoneAMigrationBatch, (task["task_id"], 1))
        batch.verified_json = saved_verified["json"]
        db.commit()
    assert env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/retry").status_code == 200
    before_calls = len(env[2].requests)
    resumed, audit = resume(env, task)
    assert audit is None
    assert resumed["status"] == "failed"
    assert len(env[2].requests) == before_calls


def test_frozen_replacement_v1_trace_defects_keeps_legacy_matching(env, monkeypatch):
    from types import SimpleNamespace

    from semantica_agent.modules.documents.semantic_extraction import trace_defects

    inv = SimpleNamespace(
        obligations=[
            SimpleNamespace(
                id="o1",
                kind="CONDITION",
                polarity="REQUIRED",
                source_span="status",
                value_or_operator="status",
            )
        ]
    )
    vote = SimpleNamespace(
        source_id=A,
        dispositions=[SimpleNamespace(obligation_id="o1", disposition="COVERED", claim_ids=["m1"])],
    )
    claim = SimpleNamespace(
        mention_id="m1",
        statement_type="definition",
        summary_claim="status.flag applies",
        conditions=[],
        exceptions=[],
        applicable_scope="",
        effective_from=None,
        effective_to=None,
    )
    assert [d.code for d in trace_defects(inv, vote, {"m1": claim}, legacy=True)] == []
    assert [d.code for d in trace_defects(inv, vote, {"m1": claim}, legacy=False)] == [
        "CONDITION_OMISSION"
    ]

    text = "# Alpha status.flag\n# Beta"

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["claims"][0]["claim"] = "status.flag applies"
        if stage.startswith("inventory"):
            for row in answer["inventories"]:
                if row["source_id"] == A:
                    row["obligations"] = [
                        dict(
                            kind="CONDITION",
                            polarity="REQUIRED",
                            value_or_operator="status",
                            evidence=dict(lines=[1, 1]),
                        )
                    ]
        if stage.startswith("audit_w"):
            for vote_row in answer["verdicts"]:
                vote_row.update(verdict="PASS", defects=[])

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        stop_before(patch, "audit_w1")
        task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert audit is None and EXECUTION_V3["repair"] == "obligation-patch-v1"
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "staged_candidate" and audit is not None
    assert not any(stage.startswith("repair") for stage, _, _ in env[2].requests)


def test_clean_multi_batch_final_redaction_performs_zero_ledger_updates(env, monkeypatch):
    from sqlalchemy import event

    env[1].zone_a_max_batch_bytes = 340
    text = "# Alpha\n# Beta\n# Gamma\n" + "g" * 160 + "\n# " + "d" * 200 + "\n# " + "e" * 200

    def transform(stage, model, payload, answer):
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    active = False
    batch_selects = []
    batch_updates = []
    call_selects = []
    call_updates = []
    original_apply = Checkpoints.apply_final_redaction

    def tracked_apply(self, *args, **kwargs):
        nonlocal active
        active = True
        try:
            return original_apply(self, *args, **kwargs)
        finally:
            active = False

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if not active:
            return
        lower = statement.lstrip().lower()
        if "zone_a_migration_batches" in lower:
            if lower.startswith("select"):
                batch_selects.append(statement)
            elif lower.startswith("update"):
                batch_updates.append(statement)
        if "zone_a_migration_calls" in lower:
            if lower.startswith("select"):
                call_selects.append(statement)
            elif lower.startswith("update"):
                call_updates.append(statement)

    event.listen(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Checkpoints, "apply_final_redaction", tracked_apply)
            task, audit = mixed(env, "PASS", text=text, transform=transform)
    finally:
        event.remove(env[0].app.state.engine, "before_cursor_execute", before_cursor_execute)
    assert task["stage"] == "staged_candidate" and audit is not None
    assert len(batch_selects) == 1
    assert len(call_selects) == 1
    assert len(batch_updates) == 0
    assert len(call_updates) == 0


def test_early_receipt_redaction_damaged_ledger_persists_failure(env):
    from semantica_agent.modules.documents.models import ZoneAMigrationBatch

    env[1].zone_a_max_batch_bytes = 340
    text = "# Alpha\n# Beta\n# Gamma\n" + "g" * 160 + "\n# " + "d" * 200
    extract_seen = 0

    def transform(stage, model, payload, answer):
        nonlocal extract_seen
        if stage == "extract":
            extract_seen += 1
            if extract_seen == 2:
                answer["sources"][0]["candidates"] = [
                    hidden_candidate(answer["sources"][0]["claims"][0]["lines"][0])
                ]
                with Session(env[0].app.state.engine) as db:
                    batch1 = db.scalars(select(ZoneAMigrationBatch).filter_by(number=1)).one()
                    batch1.verified_json = json.dumps({"_restriction_ledger": {}})
                    db.commit()

    task, audit = mixed(env, "PASS", text=text, transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["stage"] == "failed"
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE"
    with Session(env[0].app.state.engine) as db:
        persisted = db.get(ZoneAMigrationTask, task["task_id"])
        assert persisted.status == "failed" and persisted.stage == "failed"
        assert persisted.error_code == "CHECKPOINT_INCOMPLETE"


def test_shared_question_reaudit_preserves_physical_leak_diagnostic(env):
    shared = dict(
        category="condition",
        question="Which rule governs A and B?",
        impact="Shared scope",
        left_line=1,
        right_line=2,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="PHYSICAL_LEAK", obligation_id="o1")],
                    )
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning"
    sa = audit["semantic_audit"]
    assert A in sa["repair"]["blocking_sources"]
    assert any(d["code"] == "PHYSICAL_LEAK" for d in sa["defects_by_source"][A])
    assert any(
        d["code"] == "PHYSICAL_LEAK" and d["source_id"] == A for d in audit["verification_diffs"]
    )
    assert not any(
        d["code"] == "SEMANTIC_AUDIT_FAILED" and d["source_id"] == A
        for d in audit["verification_diffs"]
    )


def test_repair_prompt_instructs_combining_shared_record_targets(env):
    from semantica_agent.modules.documents.semantic_migration import _PATCH

    assert "exactly once" in _PATCH
    assert "share writable records" in _PATCH

    def transform(stage, model, payload, answer):
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == B and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(code="CONDITION_OMISSION", obligation_id="o1"),
                            dict(code="FORMULA_OR_UNIT_DRIFT", obligation_id="o1"),
                        ],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = [t for t in payload["targets"] if t["source_id"] == B]
            assert len(t_b) == 2
            shared_mid = t_b[0]["writable_mentions"][0]
            assert shared_mid in t_b[1]["writable_mentions"]
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t["id"] for t in t_b],
                    replace_mentions=[
                        dict(
                            mention_id=shared_mid,
                            value=dict(
                                lines=[2, 2],
                                term="sales",
                                type="definition",
                                claim="fixed shared mention",
                            ),
                        )
                    ],
                )
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "staged_candidate" and audit is not None


def test_shared_question_removal_reaudit_fail_blocking_merges_physical_leak(env):
    shared = dict(
        category="condition",
        question="Which rule governs A and B?",
        impact="Shared scope",
        left_line=1,
        right_line=2,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="PHYSICAL_LEAK", obligation_id="o1")],
                    )
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_b["writable_mentions"][0],
                            value=dict(
                                lines=[2, 2],
                                term="sales",
                                type="definition",
                                claim="fixed beta",
                            ),
                        )
                    ],
                    remove_questions=list(t_b["writable_questions"]),
                )
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        defects=[dict(code="UNSUPPORTED_CLAIM", obligation_id="o1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and audit is not None
    sa = audit["semantic_audit"]
    assert A in sa["repair"]["blocking_sources"]
    assert A in sa["repair"]["reaudited_sources"]
    codes = {d["code"] for d in sa["defects_by_source"][A]}
    assert {"PHYSICAL_LEAK", "UNSUPPORTED_CLAIM"} <= codes
    diff_codes = {d["code"] for d in audit["verification_diffs"] if d["source_id"] == A}
    assert {"PHYSICAL_LEAK", "UNSUPPORTED_CLAIM"} <= diff_codes


@pytest.mark.parametrize("initial_a", ["PASS", "FAIL_BLOCKING"])
def test_shared_question_reaudit_newly_reporting_physical_leak_blocks_and_preserves_diagnostic(
    env, initial_a
):
    shared = dict(
        category="condition",
        question="Which rule governs A and B?",
        impact="Shared scope",
        left_line=1,
        right_line=2,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    if initial_a == "FAIL_BLOCKING":
                        vote.update(
                            verdict="FAIL_BLOCKING",
                            defects=[dict(code="UNSUPPORTED_CLAIM", obligation_id="o1")],
                        )
                    else:
                        vote.update(verdict="PASS", defects=[])
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_b["writable_mentions"][0],
                            value=dict(
                                lines=[2, 2],
                                term="sales",
                                type="definition",
                                claim="fixed beta",
                            ),
                        )
                    ],
                    remove_questions=list(t_b["writable_questions"]),
                )
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="PHYSICAL_LEAK", obligation_id="o1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and audit is not None
    sa = audit["semantic_audit"]
    assert A in sa["repair"]["blocking_sources"]
    assert all(m["start_line"] != 1 for m in audit["verified_mentions"])
    codes = {d["code"] for d in sa["defects_by_source"][A]}
    assert "PHYSICAL_LEAK" in codes
    diff_codes = {d["code"] for d in audit["verification_diffs"] if d["source_id"] == A}
    assert "PHYSICAL_LEAK" in diff_codes
    if initial_a == "FAIL_BLOCKING":
        assert "UNSUPPORTED_CLAIM" in codes


def test_legacy_retry_after_http_429_does_not_restore_removed_question_or_duplicate_claims(
    env, monkeypatch
):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    text = "# Alpha\n# Beta\npart two\n# Gamma"
    shared = dict(
        category="condition",
        question="Which rule governs Beta and Gamma?",
        impact="Shared scope",
        left_line=2,
        right_line=4,
    )
    failed_once = False

    def respond(stage, model, payload):
        nonlocal failed_once
        if stage == "repair":
            if not failed_once:
                failed_once = True
                raise DualModelCallError(
                    stage="repair", code="MODEL_GATEWAY_ERROR", message="HTTP 429"
                )
            return dict(
                sources=[
                    dict(
                        source_id=B,
                        claims=[
                            dict(lines=[2, 2], term="sales", type="definition", claim="clean beta")
                        ],
                    ),
                    dict(
                        source_id=C,
                        claims=[
                            dict(lines=[4, 4], term="sales", type="definition", claim="clean gamma")
                        ],
                    ),
                ],
                questions=[],
            )
        return None

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][1]["claims"] = [
                dict(lines=[2, 3], term="sales", type="definition", claim="crossing beta")
            ]
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] in (B, C) and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", text=text, respond=respond, transform=transform)
    assert audit is None
    assert task["status"] == "failed" and task["error_code"] == "MODEL_GATEWAY_ERROR"
    assert env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/retry").status_code == 200
    resumed, audit = resume(env, task)
    assert resumed["stage"] == "staged_candidate" and audit is not None
    assert audit["business_questions"] == []
    beta_claims = [m for m in audit["verified_mentions"] if m["start_line"] == 2]
    assert [m["summary_claim"] for m in beta_claims] == ["clean beta"]


def test_same_piece_reaudit_fail_blocking_upgraded_to_incomplete_merges_defects(env):
    shared = dict(
        category="condition",
        question="Which rule governs A and B?",
        impact="Shared scope",
        left_line=1,
        right_line=2,
    )

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["questions"] = [shared]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        defects=[dict(code="UNSUPPORTED_CLAIM", obligation_id="o1")],
                    )
                elif vote["source_id"] == B and model == MODELS[1]:
                    vote.update(verdict="FAIL_REPAIRABLE", defects=[])
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage == "repair":
            t_b = next(t for t in payload["targets"] if t["source_id"] == B)
            answer["patches"] = [
                dict(
                    source_id=B,
                    target_ids=[t_b["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t_b["writable_mentions"][0],
                            value=dict(
                                lines=[2, 2],
                                term="sales",
                                type="definition",
                                claim="fixed beta",
                            ),
                        )
                    ],
                    remove_questions=list(t_b["writable_questions"]),
                )
            ]
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                if vote["source_id"] == A and model == MODELS[1]:
                    vote.update(
                        verdict="INCOMPLETE",
                        defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])

    task, audit = mixed(env, "PASS", transform=transform)
    assert task["stage"] == "verify_warning" and audit is not None
    sa = audit["semantic_audit"]
    assert A in sa["repair"]["blocking_sources"]
    assert sa["verifier_verdicts"]["verifier_1"][A]["verdict"] == "INCOMPLETE"
    codes = {d["code"] for d in sa["defects_by_source"][A]}
    assert {"UNSUPPORTED_CLAIM", "CONDITION_OMISSION"} <= codes
    diff_codes = {d["code"] for d in audit["verification_diffs"] if d["source_id"] == A}
    assert {"UNSUPPORTED_CLAIM", "CONDITION_OMISSION"} <= diff_codes


def test_corrupted_terminal_receipt_unhashable_capacity_reason_fails_closed(env):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    failed_once = False

    def respond(stage, model, payload):
        nonlocal failed_once
        if stage == "repair" and not failed_once:
            failed_once = True
            raise DualModelCallError(stage="repair", code="MODEL_GATEWAY_ERROR", message="HTTP 429")
        return None

    task, audit = mixed(env, "PASS", respond=respond)
    assert audit is None
    assert task["status"] == "failed" and task["error_code"] == "MODEL_GATEWAY_ERROR"
    with Session(env[0].app.state.engine) as db:
        row = db.scalars(
            select(ZoneAMigrationCall).filter_by(
                task_id=task["task_id"], stage="repair", state="failed"
            )
        ).one()
        data = json.loads(row.response_json)
        data["reason"] = "MIGRATION_MODEL_OUTPUT_LIMIT"
        data["capacity_reason"] = []
        row.error_code = "MIGRATION_MODEL_OUTPUT_LIMIT"
        row.response_json = json.dumps(data)
        db.commit()
    assert env[0].post(ZONE + "/migration-tasks/" + task["task_id"] + "/retry").status_code == 200
    resumed, audit = resume(env, task)
    assert audit is None
    assert resumed["status"] == "failed" and resumed["error_code"] == "CHECKPOINT_INCOMPLETE"


def test_nested_legacy_split_restores_crossing_records_in_deterministic_order(env, monkeypatch):
    from semantica_agent.modules.documents.migrator import DualModelCallError

    text = "# Alpha\npart two\npart three\npart four"
    split_paths = set()

    def respond(stage, model, payload):
        if stage == "repair":
            source_id = payload["sources"][0]["id"]
            lines = [n for n, _ in payload["sources"][0]["rows"]]
            if len(lines) > 1 and source_id not in split_paths:
                split_paths.add(source_id)
                raise DualModelCallError(
                    stage="repair",
                    code="MIGRATION_MODEL_OUTPUT_LIMIT",
                    message="length",
                    capacity_reason="finish_length",
                )
            return dict(
                sources=[
                    dict(
                        source_id=source_id,
                        claims=[
                            dict(
                                lines=[lines[0], lines[-1]],
                                term="sales",
                                type="definition",
                                claim=f"leaf {lines[0]}-{lines[-1]}",
                            )
                        ],
                    )
                ],
                questions=[],
            )
        return None

    def transform(stage, model, payload, answer):
        if stage == "extract":
            answer["sources"][0]["claims"] = [
                dict(lines=[1, 4], term="sales", type="definition", claim="cross root"),
                dict(lines=[1, 2], term="sales", type="definition", claim="cross left"),
                dict(lines=[3, 4], term="sales", type="definition", claim="cross right"),
            ]
        if stage.startswith("audit_w"):
            for vote in answer["verdicts"]:
                if model == MODELS[1]:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    )
                else:
                    vote.update(verdict="PASS", defects=[])
        if stage.startswith("audit_repair"):
            for vote in answer["verdicts"]:
                vote.update(verdict="PASS", defects=[])

    with monkeypatch.context() as patch:
        patch.setitem(EXECUTION_V3, "repair", "replacement-v1")
        task, audit = mixed(env, "PASS", text=text, respond=respond, transform=transform)
    assert task["stage"] == "staged_candidate" and audit is not None
    claims = [m["summary_claim"] for m in audit["verified_mentions"]]
    assert claims == [
        "leaf 1-1",
        "leaf 2-2",
        "leaf 3-3",
        "leaf 4-4",
        "cross root",
        "cross left",
        "cross right",
    ]


def test_same_source_extracted_patches_allow_distinct_explanatory_reasons(env):
    text = "line one\nline two"

    def transform(stage, model, payload, answer):
        if stage.startswith("extract"):
            answer["sources"][0]["claims"] = [
                dict(lines=[1, 1], term="a", type="definition", claim="old a"),
                dict(lines=[2, 2], term="b", type="definition", claim="old b"),
            ]
        elif stage.startswith("inventory"):
            answer["inventories"][0]["obligations"] = [
                dict(kind="DEFINITION", polarity="REQUIRED", evidence=dict(lines=[1, 1])),
                dict(kind="DEFINITION", polarity="REQUIRED", evidence=dict(lines=[2, 2])),
            ]
        elif stage.startswith("audit_w") and model == MODELS[1]:
            answer["verdicts"][0].update(
                verdict="FAIL_REPAIRABLE",
                dispositions=[
                    dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1"]),
                    dict(obligation_id="o2", disposition="COVERED", claim_ids=["m2"]),
                ],
                defects=[
                    dict(code="CONDITION_OMISSION", claim_id="m1", obligation_id="o1"),
                    dict(code="SCOPE_DRIFT", claim_id="m2", obligation_id="o2"),
                ],
            )
        elif stage.startswith("audit_w") or stage.startswith("audit_repair"):
            answer["verdicts"][0].update(
                verdict="PASS",
                dispositions=[
                    dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1"]),
                    dict(obligation_id="o2", disposition="COVERED", claim_ids=["m2"]),
                ],
                defects=[],
            )

    def respond(stage, model, payload):
        if not stage.startswith("repair"):
            return None
        by_id = {m["id"]: m for m in payload["current"].get("mentions", [])}
        return dict(
            patches=[
                dict(
                    source_id=t["source_id"],
                    target_ids=[t["id"]],
                    replace_mentions=[
                        dict(
                            mention_id=t["writable_mentions"][0],
                            value=dict(
                                lines=by_id[t["writable_mentions"][0]]["lines"],
                                term=by_id[t["writable_mentions"][0]]["term"],
                                type="definition",
                                claim=f"fixed {by_id[t['writable_mentions'][0]]['term']}",
                            ),
                        )
                    ],
                    resolution="EXTRACTED",
                    reason=f"Clarified target {i + 1}.",
                )
                for i, t in enumerate(payload["targets"])
            ]
        )

    task, audit = mixed(env, "PASS", text=text, respond=respond, transform=transform)
    assert (task["stage"], task["failure_stage"], task["error_code"]) == (
        "staged_candidate",
        None,
        None,
    )
    assert audit is not None
    assert {m["summary_claim"] for m in audit["verified_mentions"]} == {"fixed a", "fixed b"}
