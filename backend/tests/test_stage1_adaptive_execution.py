import json
from collections import Counter
from io import BytesIO
from itertools import combinations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_stage1_semantic_v2 import BUDGET, MODELS, run, second, upload
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.documents import semantic_migration
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    HttpPlatformDualModelClient,
)
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.documents.semantic_extraction import _owner
from semantica_agent.modules.documents.semantic_spans import group_spans, subdivide_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.wire import EvidenceIndex


def document(count):
    return "\n".join(f"# Source {chr(65 + i)}" for i in range(count))


def error(stage, code="MIGRATION_MODEL_OUTPUT_LIMIT", reason="finish_length"):
    raise DualModelCallError(
        stage=stage,
        code=code,
        message="gateway",
        capacity_reason=reason if code == "MIGRATION_MODEL_OUTPUT_LIMIT" else None,
    )


@pytest.fixture
def legacy_repair(monkeypatch):
    from semantica_agent.modules.documents.checkpoints import EXECUTION_V3

    monkeypatch.setitem(EXECUTION_V3, "repair", "replacement-v1")


@pytest.fixture
def gateway(env, monkeypatch):
    fake = env[2]
    original = fake.call_semantic_stage
    fake.requests = []
    fake.respond = lambda **kw: None

    def call(*, stage, payload, model, **kw):
        meta = kw.get("execution") or payload["execution"]
        assert set(meta) == {"node", "root", "path", "round"} and len(meta["node"]) == 64
        fake.requests.append((stage, model, meta["path"], payload))
        result = fake.respond(stage=stage, path=meta["path"], model=model, payload=payload)
        if result is not None:
            return result
        answer = original(stage=stage, payload=payload, model=model, **kw)
        if stage.startswith("audit"):
            for row, vote in zip(payload["sources"], answer["verdicts"], strict=True):
                vote["dispositions"] = [
                    dict(obligation_id=o["id"], claim_ids=["m1"], disposition="COVERED")
                    for o in row["own_inventory"]
                ]
        return answer

    monkeypatch.setattr(fake, "call_semantic_stage", call)
    return fake


def split_root(stage, path, **kw):
    if stage == "extract" and not path:
        error(stage)


def paths(gateway, prefix="extract"):
    return [path for stage, _, path, _ in gateway.requests if stage.startswith(prefix)]


def receipts(env):
    with Session(env[0].app.state.engine) as db:
        return [
            json.loads(r)
            for r in db.scalars(
                select(ZoneAMigrationCall.response_json).order_by(ZoneAMigrationCall.created_at)
            )
        ]


def test_gateway_uses_patch_protocol_by_default(env, gateway):
    gateway.mode = "repair"
    task, _ = run(env, document(2))
    assert task["stage"] == "staged_candidate"
    assert (
        next(r for r in receipts(env) if r["stage"] == "repair")["patch_protocol"]
        == "obligation-patch-v1"
    )


def test_extract_output_limit_splits_only_failed_group(env, gateway):
    gateway.respond = split_root
    task, audit = run(env, document(4))
    assert task["stage"] == "staged_candidate"
    assert paths(gateway) == ["", "L", "R"]
    assert len(audit["verified_mentions"]) == 4
    assert [len(p["sources"]) for stage, _, _, p in gateway.requests if stage == "extract"] == [
        4,
        2,
        2,
    ]


def test_inventory_second_wave_failure_preserves_first_wave(env, gateway):
    def respond(stage, path, **kw):
        if stage == "inventory_w2" and not path:
            error(stage, reason="wire_bytes")

    gateway.respond = respond
    assert run(env, document(6))[0]["stage"] == "staged_candidate"
    assert paths(gateway, "inventory") == ["", "", "L", "R"] * 2
    assert sum(s == "inventory_w1" for s, *_ in gateway.requests) == 2


def test_audit_failure_preserves_other_verifier(env, gateway):
    second(env[0])

    def respond(stage, path, model, **kw):
        if stage == "audit_w1" and not path and model == MODELS[2]:
            error(stage, reason="content_bytes")

    gateway.respond = respond
    assert run(env, document(2))[0]["stage"] == "staged_candidate"
    assert Counter(m for s, m, *_ in gateway.requests if s == "audit_w1") == {
        MODELS[1]: 1,
        MODELS[2]: 3,
    }


def test_invalid_response_retries_once_then_splits(env, gateway):
    gateway.respond = lambda stage, path, **kw: {} if stage == "extract" and not path else None
    assert run(env, document(2))[0]["stage"] == "staged_candidate"
    assert paths(gateway) == ["", "", "L", "R"]
    first, second, *_ = receipts(env)
    assert first["kind"] == "validation_retry" and second["kind"] == "split"
    assert first["node_digest"] == second["node_digest"]


def test_output_limit_has_no_same_request_retry(env, gateway):
    gateway.respond = split_root
    task, _ = run(env, "short")
    assert task["error_code"] == "MIGRATION_MODEL_OUTPUT_LIMIT"
    assert paths(gateway) == [""] and receipts(env)[0]["kind"] == "terminal"


def spans(*texts):
    return group_spans(
        Piece([dict(line_no=n, section_id="s", text=t) for n, t in enumerate(texts, 1)], []), 1
    )


def test_single_span_bisects_physical_lines():
    root = spans("a", "b", "c")
    (left,), (right,) = subdivide_spans(root)
    assert (left.start_line, left.end_line, right.start_line, right.end_line) == (1, 2, 3, 3)
    assert left.lines + right.lines == root[0].lines


def test_single_unicode_line_bisects_by_codepoint():
    root = spans("文🙂" * 129)
    (left,), right = subdivide_spans(root)
    (a,), (b,) = subdivide_spans(right)
    assert left.text + a.text + b.text == root[0].text
    assert [(s.start_offset, s.end_offset) for s in (left, a, b)] == [
        (0, 129),
        (129, 193),
        (193, 258),
    ]
    assert subdivide_spans([b]) is None


def test_context_never_acquires_ownership(env, gateway):
    env[1].zone_a_max_batch_bytes = 1024

    def respond(stage, payload, **kw):
        if stage == "extract":
            n = payload["context"][-1][0]
            return dict(
                sources=[
                    dict(
                        source_id=payload["sources"][0]["id"],
                        claims=[dict(lines=[n, n], term="a", claim="b", type="definition")],
                    )
                ]
            )

    gateway.respond = respond
    task, audit = run(env, "a" * 800 + "\n" + "b" * 800)
    assert task["error_code"] == "MODEL_RESPONSE_INVALID" and audit is None


def test_same_line_fragments_have_distinct_owners():
    left, right = subdivide_spans(spans("a" * 64 + "b" * 64))
    owned = left + right
    wire = Stage1ExtractWireV3(
        sources=[
            dict(
                source_id=s.source_id,
                claims=[dict(lines=[1, 1], term="t", claim=s.text, type="definition")],
                candidates=[dict(lines=[1, 1], term="t", summary=s.text, proposed_column="a" * 64)],
            )
            for s in owned
        ]
    )
    result = materialize_extract_v3(
        wire, version_id="v", spans=owned, evidence=EvidenceIndex(owned)
    )
    assert _owner(result.candidates[1], owned) == right[0]
    assert result.subset(left).mentions == result.mentions[:1]
    assert result.subset(right).candidates == result.candidates[1:]
    _, blocked, _ = result.sanitize(owned, "warehouse")
    assert [b["source_id"] for b in blocked] == [right[0].source_id]


def test_cross_boundary_claim_is_audited_in_full(env, gateway):
    def respond(stage, path, **kw):
        if stage == "audit_w1" and not path:
            error(stage)

    gateway.respond = respond
    text = "first statement\nsecond statement"
    assert run(env, text)[0]["stage"] == "staged_candidate"
    children = [p["sources"][0] for s, _, path, p in gateway.requests if s == "audit_w1" and path]
    assert [len(c["own_inventory"]) for c in children] == [1, 0] * 2
    assert all(
        c["claims"][0]["claim"] == text and c["dependencies"][0]["text"] == text for c in children
    )
    assert children[1]["claims"][0]["read_only"]


def test_cross_piece_split_preserves_pair_space(env, gateway):
    env[1].zone_a_max_batch_bytes = 1024

    def respond(stage, path, **kw):
        if stage.startswith("cross_piece") and (not path or path == "LL"):
            error(stage)

    gateway.respond = respond
    assert (
        run(env, "\n".join(chr(97 + i) * 800 for i in range(3)))[0]["stage"] == "staged_candidate"
    )
    pairs = [
        tuple(piece["piece_number"] for piece in p["pieces"])
        for s, _, path, p in gateway.requests
        if s.startswith("cross_piece") and path
    ]
    assert set(pairs) == set(combinations([1, 2, 3], 2)) and pairs.count((1, 2)) == 6


def test_cross_piece_split_partitions_claims_and_rejects_empty_sides_and_unique_stages(
    env, gateway
):
    first = dict(lines=[1, 1], claim="alpha")
    crossing = dict(lines=[1, 2], claim="both")
    other = (2, [(spans("other")[0], dict(claims=[]))])

    def divide(a):
        return semantic_migration._cross_divide(
            [
                (1, [(spans(a, "beta")[0], dict(claims=[first, crossing], candidates=[first]))]),
                other,
            ]
        )

    left, right = divide("alpha")
    assert left[0][1][0][1]["claims"] == [first]
    summary = right[0][1][0][1]
    assert not summary["claims"] and not summary.get("candidates")
    assert summary["dependencies"] == [
        dict(record=crossing, read_only=True, evidence=[[1, "alpha"], [2, "beta"]])
    ]
    assert not divide("") and not divide("  ")
    env[1].zone_a_max_batch_bytes = 1024

    def respond(stage, path, **kw):
        if stage.startswith("cross_piece") and path in ("", "L", "LL"):
            error(stage)

    gateway.respond = respond
    assert run(env, "a" * 800 + "\n" + "b" * 800)[0]["stage"] == "staged_candidate"
    stages = [s for s, _, path, _ in gateway.requests if s.startswith("cross_piece") and path]
    assert set(stages) == {f"cross_piece_audit_w{i}" for i in (2, 3, 4, 5, 8, 9)}
    assert Counter(stages) == {s: 2 for s in set(stages)}


def test_large_cross_piece_split_preserves_all_pairs():
    group = [
        (n, [(spans("text")[0], dict(claims=[dict(term=f"t{n // 2}", type="definition")]))])
        for n in range(24)
    ]
    children = semantic_migration._cross_divide(group)
    assert all(2 <= len(child) < len(group) for child in children)
    assert {pair for child in children for pair in combinations([n for n, _ in child], 2)} == set(
        combinations(range(24), 2)
    )


def test_prediction_splits_divisible_singleton(env, gateway):
    env[1].platform_model_budgets[MODELS[0]] = BUDGET.model_copy(
        update=dict(output=256, audit_output=256)
    )
    task, _ = run(env, "x" * 512)
    assert task["stage"] == "staged_candidate"
    assert len(paths(gateway)) > 1 and "" not in paths(gateway)


def interrupt(env, gateway, monkeypatch, path):
    gateway.respond = split_root
    url = upload(env[0], document(2)) + "/run"
    original = Checkpoints.invoke_call

    def stop(self, *args, **kw):
        if kw["node_call"].node.path == path:
            raise Superseded
        return original(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", stop)
        task = env[0].post(url).json()["data"]
    assert not task["outstanding_call_id"] and task["stage"] != "staged_candidate"
    return url


def test_restart_after_parent_failure_before_child_dispatch(env, gateway, monkeypatch):
    url = interrupt(env, gateway, monkeypatch, "L")
    (parent,) = receipts(env)
    assert parent["kind"] == "split" and [c["path"] for c in parent["children"]] == ["L", "R"]
    assert env[0].post(url).json()["data"]["stage"] == "staged_candidate"
    assert paths(gateway) == ["", "L", "R"]
    assert receipts(env)[0] == parent


def test_restart_after_left_child_success(env, gateway, monkeypatch):
    url = interrupt(env, gateway, monkeypatch, "R")
    assert paths(gateway) == ["", "L"]
    assert env[0].post(url).json()["data"]["stage"] == "staged_candidate"
    assert paths(gateway) == ["", "L", "R"]


@pytest.mark.parametrize(
    "corruption",
    ["range", "depth", "model", "request", "dependencies", "missing", "accounting", "json"],
)
def test_corrupt_split_marker_fails_closed(env, gateway, monkeypatch, corruption):
    url = interrupt(env, gateway, monkeypatch, "L")
    with Session(env[0].app.state.engine) as db, db.begin():
        row = db.scalar(select(ZoneAMigrationCall))
        data = json.loads(row.response_json)
        if corruption == "range":
            data["children"][0]["owned"][0][1] += 1
        elif corruption == "depth":
            data["depth"] += 1
        elif corruption == "model":
            row.model_name = "different"
        elif corruption == "request":
            row.request_sha256 = "0" * 64
        elif corruption == "dependencies":
            data["node_digest"] = "0" * 64
        elif corruption == "missing":
            data["children"].pop()
        elif corruption == "accounting":
            data["accounting"]["input_upper"] -= 1
        row.response_json = "{" if corruption == "json" else json.dumps(data)
    assert env[0].post(url).json()["data"]["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert paths(gateway) == [""]


def test_missing_parent_cannot_reissue_a_successful_child(env, gateway, monkeypatch):
    url = interrupt(env, gateway, monkeypatch, "R")
    with Session(env[0].app.state.engine) as db, db.begin():
        db.delete(db.scalars(select(ZoneAMigrationCall).filter_by(state="failed")).one())
    assert env[0].post(url).json()["data"]["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert paths(gateway) == ["", "L"]


def test_missing_extract_after_inventory_fails_closed_before_budget(env, gateway, monkeypatch):
    env[1].stage1_max_model_calls_per_task = 3
    url = upload(env[0], "short") + "/run"
    with monkeypatch.context() as patch:
        orig_waves = semantic_migration.Runner.waves

        def stop_on_audit(self, *args, **kw):
            if kw.get("extraction") is not None:
                raise Superseded
            return orig_waves(self, *args, **kw)

        patch.setattr(semantic_migration.Runner, "waves", stop_on_audit)
        env[0].post(url)
    assert [s for s, _, _, _ in gateway.requests] == ["extract", "inventory_w1", "inventory_w1"]
    with Session(env[0].app.state.engine) as db, db.begin():
        row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="extract")).one()
        db.delete(row)
    res = env[0].post(url).json()["data"]
    assert res["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert [s for s, _, _, _ in gateway.requests] == ["extract", "inventory_w1", "inventory_w1"]


def test_missing_left_sibling_receipt_fails_closed_on_restart(env, gateway, monkeypatch):
    env[1].stage1_max_model_calls_per_task = 3
    gateway.respond = split_root
    url = upload(env[0], document(2)) + "/run"
    with monkeypatch.context() as patch:

        def stop(*args):
            raise Superseded

        patch.setattr(semantic_migration.Runner, "inventory", stop)
        env[0].post(url)
    assert paths(gateway) == ["", "L", "R"]
    with Session(env[0].app.state.engine) as db, db.begin():
        (left,) = [
            r
            for r in db.scalars(select(ZoneAMigrationCall))
            if json.loads(r.response_json)["path"] == "L"
        ]
        db.delete(left)
    assert env[0].post(url).json()["data"]["error_code"] == "CHECKPOINT_INCOMPLETE"
    assert paths(gateway) == ["", "L", "R"]


@pytest.mark.parametrize("delete", [False, True])
def test_live_receipts_are_rechecked_before_audit(env, gateway, delete):
    def respond(stage, **kw):
        if stage == "inventory_w1":
            with Session(env[0].app.state.engine) as db, db.begin():
                row = db.scalars(select(ZoneAMigrationCall).filter_by(stage="extract")).one()
                if delete:
                    db.delete(row)
                else:
                    data = json.loads(row.response_json)
                    data["answer"]["sources"][0]["claims"][0]["claim"] = "changed"
                    row.response_json = json.dumps(data)

    gateway.respond = respond
    task, audit = run(env, "short")
    assert task["error_code"] == "CHECKPOINT_INCOMPLETE" and audit is None
    assert not paths(gateway, "audit")


def test_validation_retry_is_attempt_local(env, gateway):
    url = upload(env[0], "short")
    gateway.respond = lambda **kw: {} if len(gateway.requests) <= 3 else None
    assert env[0].post(url + "/run").json()["data"]["error_code"] == "MODEL_RESPONSE_INVALID"
    assert env[0].post(url + "/retry").status_code == 200
    assert env[0].post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert paths(gateway) == [""] * 4


def test_frozen_limits_cannot_change_on_restart(env, gateway, monkeypatch):
    url = interrupt(env, gateway, monkeypatch, "R")
    env[1].stage1_max_reserved_input_tokens += 1
    task = env[0].post(url).json()["data"]
    assert task["error_code"] == "BATCH_PLAN_CHANGED" and paths(gateway) == ["", "L"]


def test_sent_reservation_and_stage_match_the_request(env, gateway):
    env[1].platform_model_budgets[MODELS[0]] = BUDGET.model_copy(
        update=dict(output=256, audit_output=256)
    )

    def respond(stage, payload, **kw):
        with Session(env[0].app.state.engine) as db:
            call = db.scalars(select(ZoneAMigrationCall).filter_by(state="sent")).one()
            task = db.get(ZoneAMigrationTask, call.task_id)
            data = json.loads(call.response_json)
            assert task.outstanding_call_id == call.call_id and data["kind"] == "sent"
            assert call.request_sha256 == data["request_sha256"]
            if stage.startswith("extract"):
                assert task.stage == "generating" and data["accounting"]["output_reserved"] == 256
                return dict(
                    sources=[
                        dict(
                            source_id=s["id"],
                            claims=[
                                dict(
                                    type="definition",
                                    term="x",
                                    claim="x",
                                    lines=[s["rows"][0][0]] * 2,
                                )
                            ],
                        )
                        for s in payload["sources"]
                    ]
                )
            assert (
                task.stage == "verifying"
                and data["accounting"]["output_reserved"] == BUDGET.audit_output_reserve
            )

    gateway.respond = respond
    assert run(env, document(2))[0]["stage"] == "staged_candidate"
    assert [s for s, *_ in gateway.requests if s.startswith("extract")] == [
        "extract_w1",
        "extract_w2",
    ]


def test_unknown_parent_never_splits(env, gateway):
    def timeout(**kw):
        raise TimeoutError

    gateway.respond = timeout
    task, _ = run(env, document(2))
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN" and task["outstanding_call_id"]
    assert (
        paths(gateway) == [""]
        and receipts(env)[0]["accounting"]["output_reserved"] == BUDGET.output
    )


def test_json_retry_is_shared_across_children(env, gateway):
    def respond(stage, path, **kw):
        if not path:
            error(stage)
        if paths(gateway).count(path) == 1:
            error(stage, "MIGRATION_MODEL_INVALID_JSON")

    gateway.respond = respond
    assert run(env, document(2))[0]["error_code"] == "MIGRATION_MODEL_INVALID_JSON"
    assert paths(gateway) == ["", "L", "L", "R"]


@pytest.mark.parametrize("setting,bound", [("MAX_SPLIT_DEPTH", 1), ("MAX_TREE_NODES", 3)])
def test_depth_and_node_limit_terminate(env, gateway, monkeypatch, setting, bound):
    monkeypatch.setattr(semantic_migration, setting, bound)
    gateway.respond = lambda stage, **kw: error(stage)
    assert run(env, document(4))[0]["error_code"] == "MIGRATION_MODEL_OUTPUT_LIMIT"
    assert paths(gateway) == ["", "L"]


@pytest.mark.parametrize(
    "name,limit",
    [("model_calls_per_task", 2), ("model_calls_per_piece", 2), ("reserved_output_tokens", 16000)],
)
def test_reserved_budget_survives_restart(env, gateway, monkeypatch, name, limit):
    setattr(env[1], "stage1_max_" + name, limit)
    url = interrupt(env, gateway, monkeypatch, "R")
    assert env[0].post(url).json()["data"]["error_code"] == "MIGRATION_BUDGET_EXHAUSTED"
    assert paths(gateway) == ["", "L"]
    assert sum(r["accounting"]["output_reserved"] for r in receipts(env)) == 16000


@pytest.mark.parametrize("disable_thinking, sizes", [(True, [128, 2]), (False, [65, 63, 2])])
def test_large_inventory_is_grounded_and_audited_in_bounded_parts(
    env, gateway, disable_thinking, sizes
):
    env[1].zone_a_disable_thinking_models = {MODELS[1]} if disable_thinking else set()

    def respond(stage, path, payload, **kw):
        if not stage.startswith("inventory"):
            return None
        if not path:
            error(stage)
        (source,) = payload["sources"]
        n = source["rows"][0][0]
        items = [
            dict(kind="FACT", polarity="REQUIRED", applies_to=str(i), evidence=dict(lines=[n, n]))
            for i in range(65)
        ]
        return dict(inventories=[dict(source_id=source["id"], obligations=items + [items[0]])])

    gateway.respond = respond
    task, audit = run(env, "same\nsame")
    assert task["stage"] == "staged_candidate"
    rows = [p["sources"][0] for stage, _, _, p in gateway.requests if stage.startswith("audit")]
    assert [len(r["own_inventory"]) for r in rows] == sizes + [65, 63, 2]
    assert all(r["id"].split(".")[0] == "p1_s1" for r in rows)
    assert {tuple(o["evidence"]["lines"]) for r in rows for o in r["own_inventory"]} == {
        (1, 1),
        (2, 2),
    }
    parts = audit["semantic_audit"]["verifier_verdicts"]["verifier_1"]["p1_s1"]["partitions"]
    assert len({d["obligation_id"] for part in parts for d in part["dispositions"]}) == 130


@pytest.mark.parametrize("limit", [1, 24])
@pytest.mark.usefixtures("legacy_repair")
def test_split_repair_keeps_crossing_claim_and_checks_budget(env, gateway, limit):
    env[1].stage1_max_repair_calls_per_piece = limit
    gateway.mode = "repair"

    def respond(stage, path, **kw):
        if stage in ("repair", "audit_repair_w1") and not path:
            error(stage)

    gateway.respond = respond
    task, audit = run(env, "# First\n# Second\nstatement")
    if limit == 1:
        assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED" and paths(gateway, "repair") == [
            ""
        ]
        return
    assert task["stage"] == "staged_candidate"
    assert paths(gateway, "repair") == ["", "L", "R"]
    assert paths(gateway, "audit_repair") == ["", "L", "R"] * 2
    assert [s["source_id"] for s in audit["semantic_audit"]["source_coverage"]] == [
        "p1_s1",
        "p1_s2",
    ]
    assert [m["summary_claim"] for m in audit["verified_mentions"]].count(
        "# Second\nstatement"
    ) == 1
    for stage, _, path, payload in gateway.requests:
        if stage == "repair" and path:
            assert (
                payload["sources"][0]["immutable_dependencies"][0]["evidence"]
                == "# Second\nstatement"
            )


def split_repair(stage, path, payload, **kw):
    if stage == "audit_w1":
        (row,) = payload["sources"]
        oid = row["own_inventory"][0]["id"]
        return dict(
            verdicts=[
                dict(
                    source_id=row["id"],
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[dict(obligation_id=oid, disposition="COVERED", claim_ids=["m1"])],
                    defects=[dict(code="CONDITION_OMISSION", obligation_id=oid)],
                )
            ]
        )
    if stage == "repair" and not path:
        error(stage)


@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.usefixtures("legacy_repair")
def test_split_repair_preserves_crossing_business_question(env, gateway, echo):
    def respond(stage, path, **kw):
        gateway.mode = (
            "question" if stage == "extract" or (stage == "repair" and echo and path == "R") else ""
        )
        return split_repair(stage, path, **kw)

    gateway.respond = respond
    task, audit = run(env, "gross\nnet")
    assert task["stage"] == "verify_warning" and task["requires_human_review"]
    (question,) = audit["business_questions"]
    assert (question["first"], question["second"]) == ("gross", "net")
    assert paths(gateway, "repair") == ["", "L", "R"]
    for stage, _, path, payload in gateway.requests:
        if stage == "repair" and path:
            assert question["question"] in str(payload["sources"][0]["immutable_dependencies"])


@pytest.mark.usefixtures("legacy_repair")
def test_multi_source_split_repair_preserves_shared_business_question(env, gateway):
    def respond(stage, path, payload, **kw):
        if stage == "extract":
            return dict(
                sources=[
                    dict(
                        source_id=s["id"],
                        claims=[
                            dict(
                                type="definition",
                                term="amount",
                                claim=s["rows"][0][1],
                                lines=[s["rows"][0][0]] * 2,
                            )
                        ],
                    )
                    for s in payload["sources"]
                ],
                questions=[
                    dict(
                        category="definition",
                        question="Which applies?",
                        impact="Changes metric",
                        left_line=payload["sources"][0]["rows"][0][0],
                        right_line=payload["sources"][1]["rows"][0][0],
                    )
                ],
            )
        if stage == "audit_w1":
            return dict(
                verdicts=[
                    dict(
                        source_id=row["id"],
                        verdict="FAIL_REPAIRABLE",
                        dispositions=[
                            dict(
                                obligation_id=row["own_inventory"][0]["id"],
                                disposition="COVERED",
                                claim_ids=["m1"],
                            )
                        ],
                        defects=[
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id=row["own_inventory"][0]["id"],
                            )
                        ],
                    )
                    for row in payload["sources"]
                ]
            )
        if stage == "repair" and not path:
            error(stage)
        if stage == "repair" and path:
            return dict(
                sources=[
                    dict(
                        source_id=s["id"],
                        claims=[
                            dict(
                                type="definition",
                                term="amount",
                                claim=s["rows"][0][1],
                                lines=[s["rows"][0][0]] * 2,
                            )
                        ],
                    )
                    for s in payload["sources"]
                ]
            )

    gateway.respond = respond
    task, audit = run(env, "# A\ngross\n# B\nnet")
    assert task["stage"] == "verify_warning" and task["requires_human_review"]
    (question,) = audit["business_questions"]
    assert question["first"] != question["second"]
    assert paths(gateway, "repair") == ["", "L", "R"]


@pytest.mark.usefixtures("legacy_repair")
def test_knowledge_only_split_repair_redacts_frozen_crossing_extract_claim(env, gateway):
    secret = "prohibited_field"

    def respond(stage, path, payload, **kw):
        if stage == "extract":
            (s,) = payload["sources"]
            first, last = s["rows"][0][0], s["rows"][-1][0]
            return dict(
                sources=[
                    dict(
                        source_id=s["id"],
                        claims=[
                            dict(
                                type="definition",
                                term="amount",
                                claim=secret,
                                lines=[first, last],
                            )
                        ],
                    )
                ]
            )
        if stage == "repair" and path:
            (s,) = payload["sources"]
            line = s["rows"][0][0]
            return dict(
                sources=[
                    dict(
                        source_id=s["id"],
                        claims=[
                            dict(type="definition", term="amount", claim="net", lines=[line, line])
                        ],
                        candidates=[]
                        if path == "L"
                        else [
                            dict(
                                term="amount",
                                summary="net",
                                lines=[line, line],
                                proposed_column=secret,
                            )
                        ],
                    )
                ]
            )
        return split_repair(stage, path, payload)

    gateway.respond = respond
    task, audit = run(env, "gross\nnet")
    assert task["stage"] == "verify_warning" and audit
    reaudits = [p for s, _, _, p in gateway.requests if s.startswith("audit_repair")]
    assert reaudits and secret not in str(reaudits)
    assert secret not in str(receipts(env)) and secret not in str(audit)


@pytest.mark.usefixtures("legacy_repair")
def test_knowledge_only_split_repair_redacts_earlier_sibling_and_reaudit(env, gateway):
    secret = "prohibited_field"

    def respond(stage, path, payload, **kw):
        if stage == "repair" and path:
            (source,) = payload["sources"]
            lines = [source["rows"][0][0]] * 2
            return dict(
                sources=[
                    dict(
                        source_id=source["id"],
                        claims=[
                            dict(
                                type="definition",
                                term="amount",
                                claim=secret if path == "L" else "net",
                                lines=lines,
                            )
                        ],
                        candidates=[]
                        if path == "L"
                        else [
                            dict(term="amount", summary="net", lines=lines, proposed_column=secret)
                        ],
                    )
                ]
            )
        return split_repair(stage, path, payload)

    gateway.respond = respond
    task, audit = run(env, "gross\nnet")
    assert task["stage"] == "verify_warning" and audit
    assert paths(gateway, "repair") == ["", "L", "R"]
    reaudits = [p for s, _, _, p in gateway.requests if s.startswith("audit_repair")]
    assert reaudits and secret not in str(reaudits)
    assert secret not in str(receipts(env)) and secret not in str(audit)


def test_input_limit_prevents_first_gateway_call(env, gateway):
    env[1].stage1_max_reserved_input_tokens = 1024
    task, _ = run(env)
    assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED"
    assert not gateway.requests and not receipts(env)


def test_prediction_packs_groups_and_attempts_atomic_evidence(env, gateway):
    env[1].platform_model_budgets[MODELS[1]] = BUDGET.model_copy(update=dict(audit_output=256))
    task, _ = run(env, document(4))
    assert task["stage"] == "staged_candidate"
    for prefix in ("inventory", "audit"):
        sizes = [(m, len(p["sources"])) for s, m, _, p in gateway.requests if s.startswith(prefix)]
        second_sizes = [4] if prefix == "inventory" else [3, 1]
        assert sizes == [(MODELS[1], 1)] * 4 + [(MODELS[2], n) for n in second_sizes]


@pytest.mark.parametrize("finish,overflow", [("length", 0), ("stop", 1)])
def test_usage_overrun_precedes_length_and_bounded_wire_overflow(monkeypatch, finish, overflow):
    raw = json.dumps(
        dict(choices=[dict(finish_reason=finish)], usage=dict(completion_tokens=4001))
    ).encode()
    limit = len(raw) - overflow

    class Response(BytesIO):
        def read(self, size):
            assert size == limit + 1
            return super().read(size)

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(raw))
    with pytest.raises(DualModelCallError) as err:
        HttpPlatformDualModelClient()._complete(
            "extract",
            "https://example.invalid",
            "",
            "id",
            b"{}",
            4000,
            semantic=True,
            wire_limit=limit,
        )
    assert err.value.code == "MODEL_USAGE_OVERRUN" and err.value.capacity_reason is None
    assert err.value.diagnostic["usage"]["completion_tokens"] == 4001


def test_usage_overrun_never_splits(env, gateway):
    gateway.respond = lambda stage, **kw: error(stage, "MODEL_USAGE_OVERRUN")
    task, _ = run(env, document(2))
    assert task["error_code"] == "MODEL_USAGE_OVERRUN" and paths(gateway) == [""]
    assert receipts(env)[0]["kind"] == "terminal"


def test_partial_tree_cannot_stage_document(env, gateway):
    def respond(stage, path, **kw):
        if path != "L":
            error(stage)

    gateway.respond = respond
    task, audit = run(env, document(2))
    assert task["stage"] == "failed" and audit is None and paths(gateway) == ["", "L", "R"]
    with Session(env[0].app.state.engine) as db:
        assert not db.get(ZoneAMigrationTask, task["task_id"]).candidate_manifest_sha256


def test_budget_exhausted_replan_requires_changed_plan(env, gateway):
    client, settings, _ = env
    settings.stage1_max_reserved_input_tokens = 1024
    url = upload(client, "short")
    failed = client.post(url + "/run").json()["data"]
    assert failed["error_code"] == "MIGRATION_BUDGET_EXHAUSTED"
    same_plan = client.post(url + "/retry")
    assert same_plan.status_code == 409 and same_plan.json()["code"] == "TASK_NOT_RETRYABLE"
    settings.stage1_max_reserved_input_tokens = 2_000_000
    replanned = client.post(url + "/retry")
    assert replanned.status_code == 200
    fresh = replanned.json()["data"]
    assert fresh["task_id"] != failed["task_id"] and fresh["stage"] == "queued"
    done = client.post(url.rsplit("/", 1)[0] + "/" + fresh["task_id"] + "/run").json()["data"]
    assert done["stage"] == "staged_candidate"
