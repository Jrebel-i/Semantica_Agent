import json
from hashlib import sha256
from itertools import product

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_document_snapshots import kb as kb
from test_stage1_semantic_v2 import Gateway, run, second, upload
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import EXECUTION_V3, Checkpoints, Superseded
from semantica_agent.modules.documents.models import (
    ZoneADocumentVersion,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.semantic_migration import (
    _KNOWLEDGE_PROMPTS,
    PROMPTS,
    _cross_units,
)
from semantica_agent.modules.documents.semantic_spans import group_spans, partition, source_payload
from semantica_agent.modules.operations.model_policy import resolve_model_policy


def plan(texts, limit=24576, **metadata):
    lines = [
        dict(line_no=i, text=text, section_id="s", **metadata) for i, text in enumerate(texts, 1)
    ]
    return partition(lines, [dict(section_id="s", title="ignored")], limit, lambda *_: None)


def test_partition_depends_only_on_capacity_and_coordinates():
    def boundaries(text):
        return [
            [(s.start_line, s.end_line) for s in group_spans(p, n)]
            for n, p in enumerate(plan([text] * 3000, 4200), 1)
        ]

    assert boundaries("```") == boundaries("|a|") == boundaries("abc") == boundaries("# b")


def test_no_format_dependent_row_caps():
    for text in ["| x |", "- x", "```", "x"]:
        (piece,) = plan([text] * 200)
        (span,) = group_spans(piece, 1)
        assert span.end_line == 200


def test_no_format_dependent_context():
    a, b, c = plan(["中" * 200, "x" * 600, "z" * 600], 600)
    assert source_payload(b, group_spans(b, 2))["context"] == [[1, "中" * 170], [3, "z" * 512]]
    assert a.context[0]["line_no"] == c.context[0]["line_no"] == 2


def test_all_required_sources_receive_blind_inventory(env):
    client, _, gateway = env
    second(client)
    task, _ = run(env, "# A\nfirst\n# B\nsecond")
    assert task["stage"] == "staged_candidate"
    inventories = [p for stage, _, p in gateway.calls if stage.startswith("inventory")]
    assert len(inventories) == 2 and inventories[0] == inventories[1]
    assert [s["id"] for s in inventories[0]["sources"]] == ["p1_s1", "p1_s2"]
    assert all(set(s) == {"id", "rows"} for s in inventories[0]["sources"])


def test_stage2_all_required_sources_receive_blind_inventory(kb):
    from types import SimpleNamespace

    from test_evidence_ledger import rule
    from test_semantic_wire_v3 import frozen_source
    from test_stage2_semantic_v2 import setup

    from semantica_agent.modules.distillation import semantic_batches, semantic_verify

    engine, settings, run = setup(kb)
    sources = [frozen_source("alpha"), frozen_source("beta", first=12)]
    models = semantic_batches.platform(engine, settings)
    waves = []

    def run_call(stage, packet, keys, *, validate, **kwargs):
        assert stage == "extract"
        rows = json.loads(json.loads(packet)["messages"][1]["content"])["sources"]
        assert [s["id"] for s in rows] == keys
        claims = [
            dict(
                source_id=s["id"],
                lines=[s["rows"][0][0]] * 2,
                rule=rule(effective_from=None, assertion=s["rows"][0][1]),
            )
            for s in rows
        ]
        return validate(dict(claims=claims), set()), False

    def run_calls_parallel(specs):
        waves.append([s["role"] for s in specs])
        replies = []
        for spec in specs:
            packet = json.loads(spec["request_bytes"])
            rows = json.loads(packet["messages"][1]["content"])["sources"]
            if spec["stage"].startswith("inv_"):
                assert rows == [
                    dict(id=s["id"], rows=[[s["anchor"]["start_line"], s["text"]]]) for s in sources
                ]
                answer = dict(
                    inventories=[
                        dict(
                            source_id=s["id"],
                            obligations=[
                                dict(
                                    kind="FACT",
                                    polarity="REQUIRED",
                                    evidence=dict(lines=[s["rows"][0][0]] * 2),
                                )
                            ],
                        )
                        for s in rows
                    ]
                )
            else:
                assert all(
                    s["own_inventory"][0]["id"] == "o1" and s["claims"][0]["id"] == "r1"
                    for s in rows
                )
                answer = dict(
                    verdicts=[
                        dict(
                            source_id=s["id"],
                            verdict="PASS",
                            dispositions=[
                                dict(obligation_id="o1", disposition="COVERED", claim_ids=["r1"])
                            ],
                        )
                        for s in rows
                    ]
                )
            replies.append((spec["validate"](answer), False))
        return replies

    journal = SimpleNamespace(
        calls=SimpleNamespace(
            run=run, models=models, policy=semantic_batches.platform_policy(engine, settings)
        ),
        run_call=run_call,
        run_calls_parallel=run_calls_parallel,
    )
    (packed,) = semantic_verify.plan(run.target, sources, models)
    verified, issues = semantic_verify.extract(journal, packed, {})
    assert waves == [["verifier_1", "verifier_2"]] * 2
    assert not issues and verified.keys() == {s["id"] for s in sources}


def test_stage2_general_sources_skip_format_annotations(kb, monkeypatch):
    from test_document_snapshots import publish_version
    from test_evidence_sources import scope

    from semantica_agent.modules.distillation import evidence_sources

    client, settings = kb
    publish_version(client, settings, "\n| a | b |")

    def forbidden(*args):
        pytest.fail("general source recovery must not compute format metadata")

    monkeypatch.setattr(evidence_sources, "corroborated_metric_titles", forbidden)
    monkeypatch.setattr(evidence_sources, "MarkdownTables", forbidden)
    params = scope(client)
    (row,) = evidence_sources.iter_sources(**params, target="有效订单", semantic_annotations=False)
    assert not any(k.startswith("_") for k in row[0])
    assert row[2] and list(evidence_sources.iter_sources(**params, target="有效订单")) == [row]


@pytest.mark.parametrize("a,b", [("元", "美元"), ("kg", "千克"), ("U", "u")])
def test_stage2_unit_difference_requires_independent_review(a, b):
    from test_semantic_reduce import claim

    from semantica_agent.modules.distillation.semantic_reduce import (
        _bucket_proven_conflicts,
        _proven_conflict,
    )

    rules = {"a": claim(unit=a, assertion="X>=3"), "b": claim(unit=b, assertion="X<=2")}
    assert not _proven_conflict(*rules.values())
    assert not _bucket_proven_conflicts(list(rules), rules)


def test_stage2_explicit_legacy_blocks_new_work_and_reanalysis(kb):
    from test_semantic_pipeline import prepare
    from test_synthesis_control import post
    from test_synthesis_tasks import TASKS, ok

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import evidence_ledger, semantic_pipeline

    client, settings = kb
    engine, _, run = prepare(kb)
    settings.stage2_verification_protocol = "legacy"
    preview = ok(client.post(TASKS + "/preview", json=dict(mode="full")))
    start = client.post(
        TASKS,
        json=dict(
            mode="full", preview_digest=preview["preview_digest"], idempotency_key="explicit-legacy"
        ),
    )
    for response in (start, post(client, run, "resume"), post(client, run, "reanalyze")):
        assert (response.status_code, response.json()["code"]) == (412, "MODEL_POLICY_INVALID")
    with pytest.raises(AppError, match="新任务须启用独立语义核验"):
        semantic_pipeline.analyze(engine, settings, run.run_id)
    with pytest.raises(AppError, match="新任务须启用独立语义核验"):
        evidence_ledger.discover(
            engine,
            settings,
            user_id=run.user_id,
            frozen=run.frozen,
            target=run.target,
            task_id="new",
        )
    with Session(engine) as db:
        assert db.scalars(select(evidence_ledger.Run)).one().run_id == run.run_id


def test_historical_verify_v2_proposal_remains_readable_and_approvable(kb):
    from test_evidence_ledger import pair
    from test_snapshot_approval import QUEUE, approve
    from test_synthesis_candidate import _merge
    from test_synthesis_preview import data

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, settings = kb
    engine, run, uid = pair(kb)
    historical = dict(protocol="verify-v2", rules="semantic-v10")
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.config = historical
        _merge(db, live, settings)
        materialize(db, live, settings=settings, user_id=uid)
        proposal_id = live.proposal_id
    settings.stage2_verification_protocol = "legacy"
    item = data(client.get(QUEUE + "/items/" + proposal_id))
    assert item["status"] == "pending_review" and len(item["evidence_items"]) == 2
    assert approve(client, item).status_code == 200
    with Session(engine) as db:
        assert db.get(Run, run.run_id).config == historical


def test_stage2_general_prompt_snapshot():
    from semantica_agent.modules.distillation import semantic_verify

    # Changing routing guidance must invalidate prior extraction and audit checkpoints.
    assert semantic_verify.STAGE2_BEHAVIOR_REVISION == "stage2-ossie-v1"
    assert semantic_verify.PROTOCOL_V3 == "verify-v3"
    assert [sha256(prompt.encode()).hexdigest() for prompt in semantic_verify.PROMPTS] == [
        "b290a4e42067a7e80cece1adb52d122086fb031f5e282d8a244ac4bcfb969351",
        "33fbc205c9892d655a8140db2c38b036661e0b68be4c0e1d38e730533a49b130",
        "6b99e09e820e0a16565ebda616b4e22d703bbdd332fd616cfd0db6dd6f724c63",
        "a0af9ba5c60449a587a517e64a01b3a2b51582ecd3c58ec92a875796d6557ef4",
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91",
    ]


def test_prompt_has_no_domain_or_format_directives():
    expected = {
        "extract": "b05224c8fe92fad6f4abbd45e659f58c7b2a365db440c7fe338ca410314f1890",
        "repair": "706e8d9ed55e2bbf80269efb6d532780d437c0bc7ebf35ec404a5062a3874161",
        "inventory": "ced5e61fc38067fafd83f233cabcec53528be3d339533d991dab0c2d7128eaca",
        "audit": "4fd4241471dbe1abfdfed27eb1c36158da994e8368ff06f3acfe9b94e52b086b",
        "cross_piece_audit": "e290b549c9cefd4d06d4d2bfb962bba835383886e4e99a3e7856e43df4a389d5",
    }
    for prompts in (PROMPTS, _KNOWLEDGE_PROMPTS):
        assert {
            k: sha256(v.split("{", 1)[0].encode()).hexdigest() for k, v in prompts.items()
        } == expected
    assert "proposed_column" not in _KNOWLEDGE_PROMPTS["extract"]


def test_grounded_terms_exception_is_shared_by_auditors_and_never_permits_inference():
    from semantica_agent.modules.distillation import semantic_verify

    derive, _, audit, repair, _ = semantic_verify.PROMPTS
    for prompt in (PROMPTS["audit"], _KNOWLEDGE_PROMPTS["audit"], audit):
        assert (
            "Do not report PHYSICAL_LEAK for supported table names, column names, "
            "or SQL expressions present in the source." in " ".join(prompt.split())
        )
        assert "Use only the supplied evidence." in prompt
    for prompt in (derive, repair):
        assert "verbatim grounded in formula_span" in prompt
        assert "Do not infer unsupported relationships or bindings." in prompt


def test_parser_metadata_cannot_change_semantic_routing():
    def payload(**metadata):
        (piece,) = plan(["same", "text"], **metadata)
        return source_payload(piece, group_spans(piece, 1))

    assert payload() == payload(page_number=3, paragraph_index=5, kind="other")


def historical(env, complete):
    client, settings, _ = env
    url = upload(client, "one")
    tid = url.split("/")[-1]
    engine = client.app.state.engine
    policy = resolve_model_policy(engine, settings, protocol_version="semantic_v2")
    with Session(engine) as db:
        task = db.get(ZoneAMigrationTask, tid)
        version = db.get(ZoneADocumentVersion, task.version_id)
        piece = Piece(json.loads(version.lines_json), [])
        spans = group_spans(piece, 1)
        digest = sha256(b"frozen historical v2").hexdigest()
        cp = Checkpoints(sessionmaker(engine), tid, task.attempt_count, digest)
    verifier = policy.verifiers[0]
    cp.freeze_semantic_v2([piece], policy.primary.model, verifier.model)

    def store(model, stage, response):
        cp.invoke_call(
            1,
            stage,
            model.role,
            model.model,
            sha256(stage.encode()).hexdigest(),
            lambda: None,
            lambda _: response,
        )

    store(policy.primary, "extract", Gateway().extract([spans[0].wire()], "extract"))
    if complete:
        store(
            verifier,
            "inventory_w1",
            dict(
                inventories=[
                    dict(
                        source_id="p1_s1",
                        obligations=[
                            dict(id="old", kind="FACT", polarity="REQUIRED", source_span="one")
                        ],
                    )
                ]
            ),
        )
        store(
            verifier,
            "audit_w1",
            dict(
                verdicts=[
                    dict(
                        source_id="p1_s1",
                        verdict="PASS",
                        dispositions=[
                            dict(obligation_id="old", disposition="COVERED", claim_ids=["p1_s1"])
                        ],
                    )
                ]
            ),
        )
    return url


def test_v2_checkpoint_never_reinterpreted_as_v3(env):
    client, _, gateway = env
    url = historical(env, True)
    tid = url.split("/")[-1]
    receipt = json.dumps({"semantic_audit": {"protocol": "stage1-semantic-v2"}})
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.stage = "staged_candidate"
        row.verification_payload_json = receipt
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        assert row.verification_payload_json == receipt
        row.stage = "planned"
        row.verification_payload_json = None
    task = client.post(url + "/run").json()["data"]
    assert task["error_code"] == "BATCH_PLAN_CHANGED" and not gateway.calls
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, tid).verification_payload_json is None


@pytest.mark.parametrize("state", ["unknown", "sent"])
def test_partial_v2_checkpoint_requires_explicit_replan(env, state):
    client, _, gateway = env
    url = historical(env, False)
    tid = url.split("/")[-1]
    with Session(client.app.state.engine) as db, db.begin():
        call = db.scalar(select(ZoneAMigrationCall).filter_by(task_id=tid))
        call.state = state
        call.response_json = None
        db.get(ZoneAMigrationTask, tid).outstanding_call_id = cid = call.call_id
    task = client.post(url + "/run").json()["data"]
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN" and task["outstanding_call_id"] == cid
    assert client.post(url + "/retry").status_code == 409 and not gateway.calls
    assert (
        client.post(url + "/retry", params={"reconciled_call_id": cid}).json()["data"]["task_id"]
        == tid
    )
    task = client.post(url + "/run").json()["data"]
    assert task["error_code"] == "BATCH_PLAN_CHANGED" and not gateway.calls
    fresh = client.post(url + "/retry").json()["data"]
    assert fresh["task_id"] != task["task_id"] and not gateway.calls
    assert (
        client.post(url.rsplit("/", 1)[0] + "/" + fresh["task_id"] + "/run").json()["data"]["stage"]
        == "staged_candidate"
    )
    assert "sources" in gateway.calls[0][2]


def test_explicit_legacy_requires_policy_migration(env):
    from test_document_batches import Batches
    from test_document_snapshots import stage
    from test_stage1_semantic_v2 import MODELS

    from semantica_agent.request_budget import ModelBudget

    client, settings, gateway = env
    settings.stage1_verification_protocol = "legacy"
    response = client.post(
        "/api/v1/knowledge/proj_kb/zone-a/documents",
        files=[("files", ("sample.md", b"fresh", "text/markdown"))],
    )
    assert response.status_code == 412 and response.json()["code"] == "MODEL_POLICY_INVALID"
    assert not gateway.calls
    settings.model_fields_set.discard("stage1_verification_protocol")
    settings.platform_model_budgets[MODELS[1]] = ModelBudget(window=7000, output=1024, margin=512)

    class Large(Batches):
        def generate_structured_candidates(self, **kwargs):
            generated = super().generate_structured_candidates(**kwargs)
            generated["candidates"][0]["summary"] = "订单" * 2000
            return generated

    client.app.state.zone_a_migration_client = Large()
    failed = stage(client, "\n".join(f"规则 {i}" for i in range(1, 6)))
    assert (
        failed["error_code"] == "MODEL_WINDOW_EXCEEDED"
        and failed["failure_stage"] == "verify"
        and len(failed["batches"]) == 1
    )
    settings.stage1_verification_protocol = "legacy"
    settings.zone_a_max_batch_bytes = 64
    replan = client.post(
        "/api/v1/knowledge/proj_kb/zone-a/migration-tasks/" + failed["task_id"] + "/retry"
    )
    assert replan.status_code == 412 and replan.json()["code"] == "MODEL_POLICY_INVALID"
    settings.stage1_verification_protocol = "semantic_v2"
    settings.platform_model_budgets[MODELS[1]] = ModelBudget(
        window=64000, output=8000, margin=500, audit_output=4000
    )
    client.app.state.zone_a_migration_client = gateway
    migrated = client.post(
        "/api/v1/knowledge/proj_kb/zone-a/migration-tasks/" + failed["task_id"] + "/retry"
    )
    assert migrated.status_code == 200
    fresh = migrated.json()["data"]
    assert fresh["task_id"] != failed["task_id"] and not fresh["batches"]
    done = client.post(
        "/api/v1/knowledge/proj_kb/zone-a/migration-tasks/" + fresh["task_id"] + "/run"
    ).json()["data"]
    assert done["stage"] == "staged_candidate" and gateway.calls
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, fresh["task_id"])
        assert json.loads(row.batches[0].anchor_json)["_execution"] == EXECUTION_V3


def test_cross_units_cover_each_unshared_term():
    def pairs(groups):
        summaries = [
            (n, [(None, dict(claims=[dict(term=t, type="definition") for t in terms]))])
            for n, terms in enumerate(groups, 1)
        ]
        return set(_cross_units(summaries)[1])

    assert (0, 3) in pairs(["AX", "A", "B", "BY"])
    assert pairs(["A", "A", "B", "B"]) == {(0, 1), (1, 2), (2, 3)}


def test_v3_frozen_before_first_call_resumes(env, monkeypatch):
    client, settings, gateway = env
    url = upload(client, "one") + "/run"

    def crash(*args, **kwargs):
        raise Superseded

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "invoke_call", crash)
        task = client.post(url).json()["data"]
    assert "_execution" not in task["batches"][0] and not gateway.calls
    with Session(client.app.state.engine) as db:
        batch = db.get(ZoneAMigrationTask, task["task_id"]).batches[0]
        assert json.loads(batch.anchor_json)["_execution"] == EXECUTION_V3
    settings.stage1_verification_protocol = "legacy"
    assert client.post(url).json()["data"]["stage"] == "staged_candidate"
    assert gateway.calls[0][2]["sources"] == [dict(id="p1_s1", rows=[[1, "one"]])]


def test_semantic_requests_enforce_json_object_response_format():
    from semantica_agent.modules.distillation import synthesis
    from semantica_agent.modules.documents.migrator import serialize_semantic_request
    from semantica_agent.request_budget import ModelBudget

    budget = ModelBudget(window=64000, output=8000, margin=500, audit_output=4000)
    for model, audit, disabled, length in product(
        ("m", "provider/m2"), (True, False), (True, False), (0, 1, 257, 1024)
    ):
        payload = {"k": "订单" * length}
        options = dict(audit=audit, disable_thinking=disabled)
        stage1 = serialize_semantic_request(
            model=model, budget=budget, system_prompt="sys", payload=payload, **options
        )
        stage2 = synthesis.serialize(budget, model, "sys", payload, **options)
        for raw in (stage1, stage2):
            body = json.loads(raw)
            assert body["response_format"] == {"type": "json_object"}
            assert body["model"] == model and ("thinking" in body) == disabled
            assert body["max_tokens"] == (4000 if audit else 8000)
            assert json.loads(body["messages"][1]["content"]) == payload
