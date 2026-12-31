import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO
from itertools import product
from secrets import token_hex
from threading import Barrier
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import ZONE, confirm
from test_operations_admin import _seed_user
from test_postgres_projects import pg as pg

from semantica_agent.app import create_app
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    HttpPlatformDualModelClient,
    serialize_semantic_request,
)
from semantica_agent.modules.documents.models import (
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.request_budget import ModelBudget

MODELS = tuple(f"role-{i}" for i in range(3))
TABLE, COLUMN = (sha256(str(i).encode()).hexdigest()[:12] for i in range(2))
BUDGET = ModelBudget(window=64000, output=8000, margin=500, audit_output=4000)


def fixture_spans(payload):
    return [
        dict(
            source_id=s["id"],
            start_line=s["rows"][0][0],
            end_line=s["rows"][-1][0],
            text="\n".join(t for _, t in s["rows"]),
            section_id="test",
            start_offset=None,
            end_offset=None,
        )
        for s in payload["sources"]
    ]


def compact_extract(data):
    sources = []
    names = {
        "normalized_term": "term",
        "summary_claim": "claim",
        "statement_type": "type",
        "business_domain": "domain",
        "applicable_scope": "scope",
        "unresolved_terms": "unresolved",
    }
    omit = {
        "mention_id",
        "candidate_id",
        "section_id",
        "mention_role",
        "triage_category",
        "start_line",
        "end_line",
        "start_offset",
        "end_offset",
    }

    def compact(item):
        return dict(
            lines=[item["start_line"], item["end_line"]],
            **{names.get(k, k): v for k, v in item.items() if k not in omit},
        )

    for row in data["source_coverage"]:
        key = row["source_id"]
        source = dict(
            source_id=key,
            claims=[compact(m) for m in data["mentions"] if m["mention_id"] in row["mention_ids"]],
            candidates=[
                compact(c)
                for c in data["candidates"]
                if row["start_line"] <= c["start_line"] <= row["end_line"]
            ],
        )
        if row.get("skip_reason"):
            source["skip_reason"] = row["skip_reason"]
        for u in data.get("unresolved_items", []):
            if u["source_id"] == key:
                source["unresolved_reason"] = u["reason"]
        sources.append(source)
    return dict(
        sources=sources,
        questions=[
            {k: v for k, v in q.items() if k not in ("question_id", "left_quote", "right_quote")}
            for q in data.get("business_questions", [])
        ],
    )


class Gateway:
    def patch(self, payload, data):
        patches = []
        for source in data["sources"]:
            key = source["source_id"]
            targets = [t for t in payload["targets"] if t["source_id"] == key]
            mids = list(dict.fromkeys(m for t in targets for m in t["writable_mentions"]))
            qids = list(dict.fromkeys(q for t in targets for q in t["writable_questions"]))
            claims = source["claims"]
            questions = data["questions"]
            patches.append(
                dict(
                    source_id=key,
                    target_ids=[t["id"] for t in targets],
                    resolution="EXTRACTED",
                    replace_mentions=[
                        dict(mention_id=m, value=v) for m, v in zip(mids, claims, strict=False)
                    ],
                    add_mentions=claims[len(mids) :],
                    replace_questions=[
                        dict(question_id=q, value=v) for q, v in zip(qids, questions, strict=False)
                    ],
                    remove_questions=qids[len(questions) :],
                )
            )
        return dict(patches=patches)

    def __init__(self):
        self.calls = []
        self.mode = ""
        self.kind = "FACT"
        self.changes = {}

    def extract(self, spans, stage):
        mentions, coverage, candidates = [], [], []
        for span in spans:
            key = span["source_id"]
            anchor = {k: span[k] for k in ("start_line", "end_line", "start_offset", "end_offset")}
            coverage.append(dict(anchor, source_id=key, disposition="EXTRACTED", mention_ids=[key]))
            mention = dict(
                anchor,
                mention_id=key,
                section_id=span["section_id"],
                normalized_term="sales",
                summary_claim=span["text"] if stage == "extract" else "corrected",
                statement_type="definition",
                mention_role="primary_def",
                triage_category="DEFINITIONAL",
            )
            mention.update(self.changes)
            mentions.append(mention)
            if self.mode == "mapping" and key == "p1_s1":
                candidates.append(
                    dict(
                        anchor,
                        section_id=span["section_id"],
                        term="sales",
                        summary="amount",
                        candidate_id="c1",
                        proposed_column=COLUMN,
                        proposed_table_ref=TABLE,
                    )
                )
        result = dict(mentions=mentions, candidates=candidates, source_coverage=coverage)
        if self.mode == "question":
            result["business_questions"] = [
                dict(
                    question_id="q1",
                    category="formula",
                    question="Which calculation applies?",
                    impact="Totals differ",
                    left_line=1,
                    left_quote="gross",
                    right_line=2,
                    right_quote="net",
                )
            ]
        if self.mode == "missing":
            coverage.pop()
        if self.mode == "skip":
            mentions.clear()
            coverage[0].update(
                disposition="SKIPPED_NON_SEMANTIC", skip_reason="format", mention_ids=[]
            )
        return result

    def call_semantic_stage(self, *, stage, payload, model, **kwargs):
        self.calls.append((stage, model, payload))
        if stage.startswith("cross_piece_audit"):
            return dict(verdict="FAIL_BLOCKING" if self.mode == "cross" else "PASS")
        spans = fixture_spans(payload)
        if stage in ("extract", "repair"):
            data = compact_extract(self.extract(spans, stage))
            for row in data["sources"]:
                for c in row["candidates"]:
                    c["lines"][1] = c["lines"][0]
            return self.patch(payload, data) if "targets" in payload else data
        if stage.startswith("inventory"):
            return dict(
                inventories=[
                    dict(
                        source_id=s["source_id"],
                        obligations=[
                            dict(
                                kind=self.kind,
                                applies_to=model,
                                polarity="REQUIRED",
                                evidence=dict(lines=[s["start_line"], s["end_line"]]),
                            )
                        ],
                    )
                    for s in spans
                ]
            )
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "json":
            self.mode = ""
            raise DualModelCallError(
                stage=stage, code="MIGRATION_MODEL_INVALID_JSON", message="invalid"
            )
        votes = []
        for span in spans:
            key = span["source_id"]
            vote = dict(
                source_id=key,
                verdict="PASS",
                dispositions=[dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1"])],
            )
            if self.mode == "skip":
                vote.update(
                    verdict="FAIL_BLOCKING",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                )
            if self.mode == "advisory":
                vote["defects"] = [
                    dict(code=code)
                    for code in ("WORDING_VARIATION", "LABEL_VARIATION", "EQUIVALENT_DECOMPOSITION")
                ]
            if self.mode == "disagree" and model == MODELS[2]:
                vote.update(
                    verdict="FAIL_BLOCKING",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                )
            if self.mode == "bad_quote":
                vote.update(
                    verdict="FAIL_BLOCKING",
                    defects=[
                        dict(code="UNSUPPORTED_CLAIM", severity="SUBSTANTIVE", quote="invented")
                    ],
                )
            if key == "p1_s2" and (
                self.mode == "persist" or (self.mode == "repair" and "repair" not in stage)
            ):
                vote.update(
                    verdict="FAIL_REPAIRABLE",
                    defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    repair_hints=["restore condition"],
                )
            votes.append(vote)
        return dict(verdicts=votes)


@pytest.fixture
def env(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    admin = _seed_user(settings, user_id="admin", username="admin", role_id="admin")
    with TestClient(create_app(settings), headers=admin) as client:
        yield semantic_environment(client)


def semantic_environment(client):
    settings = client.app.state.settings
    settings.stage1_verification_protocol = "semantic_v2"
    settings.platform_model_budgets = dict.fromkeys(MODELS, BUDGET)
    gateway = Gateway()
    client.app.state.zone_a_migration_client = gateway
    res = client.post(
        "/api/v1/projects",
        json=dict(id="proj_kb", name="Example", type="knowledge_only", initial_members=[]),
    )
    assert res.status_code == 201, res.text
    res = client.put(
        "/api/v1/admin/platform-sk",
        json=dict(
            default_distill_model=MODELS[0],
            default_verify_model=MODELS[1],
            secondary_verify_model=MODELS[2],
            api_key=token_hex(24),
        ),
    )
    assert res.status_code == 200, res.text
    return client, settings, gateway


def second(client):
    assert (
        client.put(
            "/api/v1/admin/platform-sk", json=dict(secondary_verify_model=MODELS[2])
        ).status_code
        == 200
    )


def upload(client, text):
    res = client.post(
        ZONE + "/documents", files=[("files", ("sample.md", text.encode(), "text/markdown"))]
    )
    assert res.status_code == 200, res.text
    return ZONE + "/migration-tasks/" + res.json()["data"]["items"][0]["task_id"]


def run(env, text="Sales are recorded."):
    client = env[0]
    response = client.post(upload(client, text) + "/run")
    assert response.status_code == 200, response.text
    task = response.json()["data"]
    with Session(client.app.state.engine) as db:
        raw = db.get(ZoneAMigrationTask, task["task_id"]).verification_payload_json
    return task, json.loads(raw) if raw else None


def test_markdown_and_server_snapshot(env):
    client, settings, g = env
    second(client)
    g.mode = "advisory"
    g.changes = dict(conditions=["active"], exceptions=["refunds"])
    text = (
        "Sales apply when active except refunds.\n\n| Metric | Sales |\n|---|---|\n| Unit | 元 |"
        "\n\n# Formula\nSales = price × units.\n- active\n- except refunds"
        "\n\n```text\nprice × units\n```\n## Scope\nAll stores."
    )
    task, audit = run(env, text)
    assert task["stage"] == "staged_candidate", task
    assert audit["final_status"] == "migrating" and not audit["verification_diffs"]
    assert not audit["business_questions"] and not task["requires_human_review"]
    receipt = audit["semantic_audit"]
    assert receipt["protocol"] == "stage1-semantic-v3" and receipt["quorum_required"] == 2
    assert receipt["mentions_full"][0]["conditions"] == ["active"]
    assert receipt["mentions_full"][0]["exceptions"] == ["refunds"]
    from semantica_agent.modules.documents.snapshots import candidate_bytes

    with Session(client.app.state.engine) as db:
        snapshot = json.loads(candidate_bytes(db, task["project_id"], task["task_id"]))
    assert snapshot["semantic_mentions"] == receipt["mentions_full"]
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert snapshot["semantic_audit_receipt_sha256"] == sha256(canonical.encode()).hexdigest()
    assert receipt["advisory_notes"] and all(d["quote"] is None for d in receipt["advisory_notes"])
    mention = audit["verified_mentions"][0]
    fields = (
        "section_id",
        "start_line",
        "end_line",
        "start_offset",
        "end_offset",
        "normalized_term",
        "triage_category",
        "summary_claim",
    )
    expected = sha256(
        json.dumps({k: mention[k] for k in fields}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert mention["claim_sha256"] == expected and mention["source_authority"] is None
    for stage, model, payload in g.calls:
        if stage.startswith("inventory"):
            assert set(payload) == {"sources", "context"} and len(payload["sources"]) <= 4
        if stage.startswith("audit"):
            assert len(payload["sources"]) <= 3
            for item in payload["sources"]:
                (obligation,) = item["own_inventory"]
                assert (obligation["id"], obligation["applies_to"]) == ("o1", model)
    assert confirm(client, settings, task)["status"] == "synced"


def test_second_verifier_blocks(env):
    second(env[0])
    env[2].mode = "disagree"
    task, audit = run(env)
    assert task["stage"] == "verify_warning" and not task["candidate_manifest_sha256"]
    assert not audit["business_questions"] and not task["requires_human_review"]
    assert audit["verification_diffs"][0]["code"] == "MISSING_OBLIGATION"
    assert not audit["semantic_audit"]["repair_attempted"]


@pytest.mark.parametrize(
    "mode,changes",
    [
        ("bad_quote", {}),
        ("missing", {}),
        ("", dict(normalized_term="a" * 257)),
        ("", dict(business_domain="a" * 129)),
        ("", dict(proposed_column=COLUMN)),
        ("", {f"{TABLE}.{COLUMN}": "unexpected"}),
        ("", dict(start_line=2)),
    ],
)
def test_invalid_response_is_not_cached(env, mode, changes):
    env[2].mode = mode
    env[2].changes = changes
    task, audit = run(env)
    assert audit is None and task["error_code"] == "MODEL_RESPONSE_INVALID"
    assert task["error_detail"] == "模型响应不完整"
    assert task["stage"] == "failed" and task["outstanding_call_id"] is None


@pytest.mark.parametrize(
    "source,kind,claim,route",
    [
        ("Not eligible", "NEGATION", "eligible", None),
        ("Except refunds", "EXCEPTION", "All sales", None),
        ("sales >= 100", "FILTER", "sales > 100", None),
        ("sales >= 100", "FILTER", "sales >= 1000", None),
        ("2025-01-01 to 2025-05-01", "PERIOD", "always", None),
        ("status NOT IN (1)", "FILTER", "status IN (1)", None),
        ("Sales = price × units", "FORMULA", "Sales", ("skip", "note", "SKIP_DISTILL")),
        (
            "Except refunds",
            "EXCEPTION",
            "Except refunds",
            ("process", "context", "SCENARIO_CONTEXT"),
        ),
    ],
)
def test_false_covered_cannot_hide_mutations(env, source, kind, claim, route):
    g = env[2]
    g.kind = kind
    g.changes = dict(summary_claim=claim)
    if route:
        g.changes.update(
            zip(("statement_type", "mention_role", "triage_category"), route, strict=True)
        )
    task, audit = run(env, source)
    assert task["stage"] == "verify_warning" and audit["verification_diffs"]
    assert not audit["verified_mentions"]


def test_unjustified_skip_fails(env):
    env[2].mode = "skip"
    task, audit = run(env, "sales >= 100")
    assert task["stage"] == "verify_warning" and audit["verification_diffs"]


@pytest.mark.parametrize(
    "mode,expected", [("repair", "staged_candidate"), ("persist", "verify_warning")]
)
def test_targeted_repair_once(env, mode, expected):
    second(env[0])
    g = env[2]
    g.mode = mode
    task, audit = run(env, "# accepted\n# needs correction")
    assert task["stage"] == expected, task
    assert audit["semantic_audit"]["repair_attempted"]
    assert [m["summary_claim"] for m in audit["semantic_audit"]["mentions_full"]] == [
        "# accepted",
        "corrected",
    ]
    counts = Counter(stage for stage, _, _ in g.calls)
    assert counts["repair"] == 1 and counts["inventory_w1"] == counts["audit_repair_w1"] == 2
    for stage, _, payload in g.calls:
        if "repair" in stage:
            assert [s["id"] for s in payload["sources"]] == ["p1_s2"]


@pytest.mark.parametrize("stage", ["repair", "audit_repair_w1"])
def test_confirmed_repair_requires_actual_calls(env, stage):
    from test_document_snapshots import confirm

    from semantica_agent.modules.distillation.migration_verification import _stage1_verified
    from semantica_agent.modules.documents.snapshots import verified_payload

    client, settings, gateway = env
    gateway.mode = "repair"
    task, _ = run(env, "# accepted\n# needs correction")
    confirm(client, settings, task)
    with Session(client.app.state.engine) as db:
        identity = (
            db,
            task["project_id"],
            task["doc_id"],
            task["version_id"],
            task["candidate_manifest_sha256"],
        )
        mentions = verified_payload(*identity)["mentions"]
        refs = {
            (m["mention_id"], m["section_id"], (m["start_line"], m["end_line"], None, None))
            for m in mentions
        }
        assert refs and _stage1_verified(*identity, refs)
        call = db.scalar(select(ZoneAMigrationCall).filter_by(task_id=task["task_id"], stage=stage))
        db.delete(call)
        db.flush()
        assert not _stage1_verified(*identity, refs)


@pytest.mark.parametrize("value", ["secret", None])
def test_knowledge_receipt_replays_block_without_physical_keys(env, monkeypatch, value):
    from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
    from semantica_agent.modules.documents.semantic_migration import Runner

    client, _, g = env
    g.mode = "mapping"
    original = g.extract

    def response(spans, stage):
        data = original(spans, stage)
        candidate = data["candidates"][0]
        candidate.pop("proposed_table_ref")
        candidate["proposed_column"] = value
        return data

    g.extract = response
    observed = []
    sanitize = Runner.sanitize

    def capture(self, *args):
        result = sanitize(self, *args)
        observed.append(result)
        return result

    monkeypatch.setattr(Runner, "sanitize", capture)
    mark = Checkpoints.mark_batch_stage

    def crash(self, number, stage):
        if stage == "verify_warning":
            raise Superseded
        mark(self, number, stage)

    url = upload(client, "one") + "/run"
    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, "mark_batch_stage", crash)
        first = client.post(url).json()["data"]
    count = len(g.calls)
    assert len(observed) == 1 and observed[0][1][0]["code"] == "FABRICATED_MAPPING_BLOCKED"
    with Session(client.app.state.engine) as db:
        call = db.scalar(
            select(ZoneAMigrationCall).filter_by(
                task_id=first["task_id"], stage="extract", state="succeeded"
            )
        )
        encoded = call.response_json
        assert "proposed_column" not in encoded and "secret" not in encoded
        saved = json.loads(encoded)
        assert saved["kind"] == "success"
        assert saved["answer"]["_blocked_mappings"] == [["p1_s1", 0, ["column"]]]
        cid = call.call_id
    assert client.post(url).json()["data"]["stage"] == "verify_warning"
    assert len(g.calls) == count and len(observed) == 2 and observed[0] == observed[1]
    assert observed[1][0][0]["physical_mapping_blocked"] is True
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationCall, cid).response_json == encoded
        audit = json.loads(db.get(ZoneAMigrationTask, first["task_id"]).verification_payload_json)
        assert audit["verification_diffs"][0]["code"] == "FABRICATED_MAPPING_BLOCKED"
        assert audit["candidates"][0]["physical_mapping_blocked"] is True


def test_knowledge_null_sources_has_schema_diagnostic(env):
    client, _, gateway = env
    gateway.call_semantic_stage = lambda **kwargs: dict(sources=None)
    task, _ = run(env)
    assert task["error_code"] == "MODEL_RESPONSE_INVALID"
    with Session(client.app.state.engine) as db:
        calls = list(db.scalars(select(ZoneAMigrationCall).filter_by(task_id=task["task_id"])))
        assert len(calls) == 2 and all(
            json.loads(c.response_json)["diagnostic"]["reason"] == "schema:list_type:sources"
            for c in calls
        )


@pytest.mark.parametrize("warehouse", [True, False])
def test_local_physical_boundary(env, warehouse):
    from semantica_agent.modules.projects.models import Project

    client, _, g = env
    if warehouse:
        with Session(client.app.state.engine) as db, db.begin():
            db.get(Project, "proj_kb").project_type = "warehouse"
    g.mode = "mapping"
    task, audit = run(env, f"{TABLE}\n\n{COLUMN}" if warehouse else f"{TABLE} {COLUMN}")
    assert task["stage"] == "verify_warning"
    (candidate,) = audit["candidates"]
    assert candidate["physical_mapping_blocked"] and not any(
        k.startswith("proposed_") for k in candidate
    )
    diff, *others = audit["verification_diffs"]
    assert diff["code"] == "FABRICATED_MAPPING_BLOCKED" and "proposed_column" in diff["message"]
    if not warehouse:
        assert TABLE not in str(audit) and COLUMN not in str(audit)
        assert [item["code"] for item in others] == ["MISSING_OBLIGATION"]
    else:
        assert not others
    assert COLUMN not in diff["message"] + audit["pending_verification_items"][0]["reason"]


@pytest.mark.parametrize("mode", ["cross", ""])
def test_cross_piece_audit_and_offsets(env, mode):
    client, settings, g = env
    settings.zone_a_max_batch_bytes = 1024
    g.mode = mode
    line = "销售" * 400
    task, audit = run(env, "# Scope\n" + line + "\n\nExcept refunds")
    assert len(task["batches"]) > 2, task
    assert any(r["context"] for r in task["batches"])
    fragments = [
        s
        for stage, _, payload in g.calls
        if stage == "extract"
        for s in payload["sources"]
        if s["rows"][0][0] == 2
    ]
    assert "".join(s["rows"][0][1] for s in fragments) == line
    anchors = [r for r in task["batches"] if r["start_line"] == 2]
    assert anchors[0]["start_offset"] == 0 and anchors[-1]["end_offset"] == len(line)
    assert task["stage"] == ("verify_warning" if mode else "staged_candidate")
    if mode:
        assert audit["verification_diffs"][0]["code"] == "CROSS_PIECE_SEMANTIC_DEFECT"
    with Session(client.app.state.engine) as db:
        assert (
            db.scalar(select(ZoneAMigrationCall).filter_by(stage="cross_piece_audit")).batch_number
            == 0
        )


@pytest.mark.parametrize("protocol", ["legacy", "semantic_v2"])
def test_unknown_reconcile_and_reuse(env, protocol):
    client, settings, g = env
    g.mode = "timeout"
    task, _ = run(env)
    call_id = task["outstanding_call_id"]
    assert call_id and task["error_code"] == "MODEL_RESULT_UNKNOWN"
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationCall, call_id).state == "unknown"
    url = ZONE + "/migration-tasks/" + task["task_id"]
    assert client.post(url + "/retry").status_code == 409
    settings.stage1_verification_protocol = protocol
    retry = client.post(url + "/retry", params=dict(reconciled_call_id=call_id)).json()["data"]
    assert retry["batches"][0]["stage"] == "pending"
    g.mode = ""
    assert client.post(url + "/run").json()["data"]["stage"] == "staged_candidate"
    assert [s for s, _, _ in g.calls] == [
        "extract",
        "inventory_w1",
        "inventory_w1",
        "audit_w1",
        "audit_w1",
        "audit_w1",
    ]


def test_invalid_json_retry(env):
    client, _, g = env
    g.mode = "json"
    task, _ = run(env)
    assert task["stage"] == "staged_candidate"
    with Session(client.app.state.engine) as db:
        rows = list(db.scalars(select(ZoneAMigrationCall).filter_by(stage="audit_w1")))
        assert Counter(r.state for r in rows) == {"failed": 1, "succeeded": 2}


def test_business_contradiction_only(env):
    client, _, g = env
    g.mode = "question"
    task, audit = run(env, "Use gross\nUse net")
    assert task["requires_human_review"] and task["stage"] == "verify_warning"
    assert not audit["verification_diffs"] and audit["pending_verification_items"]
    detail = client.get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    assert detail["business_questions"] == audit["business_questions"]
    assert detail["business_questions"][0]["kind"] == "calculation"


def _legacy_gateway(env):
    from test_document_batches import Batches

    client, settings, _ = env
    settings.stage1_verification_protocol = "legacy"
    settings.model_fields_set.discard("stage1_verification_protocol")
    gateway = client.app.state.zone_a_migration_client = Batches()
    return client, settings, gateway


def _legacy_verify_failure(env):
    from test_document_snapshots import stage

    client, settings, gateway = _legacy_gateway(env)
    gateway.fail_verify = True
    task = stage(client, "订单已出票")
    return client, settings, gateway, task


@pytest.mark.parametrize("entry", ["run", "retry"])
def test_explicit_legacy_cannot_dispatch_or_retry(env, entry):
    if entry == "retry":
        client, settings, gateway, task = _legacy_verify_failure(env)
        url = f"{ZONE}/migration-tasks/{task['task_id']}/retry"
        before = len(gateway.verify_calls)
    else:
        client, settings, gateway = env
        url = upload(client, "Example") + "/run"
    settings.stage1_verification_protocol = "legacy"
    response = client.post(url)
    assert response.status_code == 412 and response.json()["code"] == "MODEL_POLICY_INVALID"
    if entry == "retry":
        assert len(gateway.verify_calls) == before
    else:
        assert not gateway.calls


def test_frozen_legacy_plan_does_not_switch_protocol(env):
    client, settings, gateway, task = _legacy_verify_failure(env)
    assert task["batches"][0]["stage"] == "verify_failed"
    settings.stage1_verification_protocol = "semantic_v2"
    gateway.fail_verify = False
    url = ZONE + "/migration-tasks/" + task["task_id"]
    assert client.post(url + "/retry").status_code == 200
    done = client.post(url + "/run").json()["data"]
    assert done["stage"] == "staged_candidate", done
    assert len(gateway.generate_calls) == 1 and len(gateway.verify_calls) == 2


def _stop_before_first_call(monkeypatch, client, url, method):
    from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded

    def stop(*args, **kwargs):
        raise Superseded

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoints, method, stop)
        return client.post(url).json()["data"]


def test_frozen_legacy_plan_before_first_call_does_not_switch_protocol(env, monkeypatch):
    client, settings, gateway = _legacy_gateway(env)
    url = upload(client, "订单已出票") + "/run"
    task = _stop_before_first_call(monkeypatch, client, url, "invoke")
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, task["task_id"]).batch_plan_sha256
        assert not db.scalar(select(ZoneAMigrationCall).filter_by(task_id=task["task_id"]))
    settings.stage1_verification_protocol = "semantic_v2"
    done = client.post(url).json()["data"]
    assert done["stage"] == "staged_candidate", done
    assert len(gateway.generate_calls) == 1 and len(gateway.verify_calls) == 1


@pytest.mark.parametrize(
    "secret,impact_tpl", [("sensitive_col_" + COLUMN[:6], "Check {s}"), ("敏感列", "请核对{s}。")]
)
@pytest.mark.parametrize("proposal_first", [True, False])
def test_knowledge_only_cross_piece_replay_redacts_rejected_values(
    env, monkeypatch, proposal_first, secret, impact_tpl
):
    from semantica_agent.modules.documents import semantic_migration
    from semantica_agent.modules.documents.checkpoints import Superseded

    client, settings, g = env
    settings.zone_a_max_batch_bytes = 256
    original = g.extract

    def extract(spans, stage):
        data = original(spans, stage)
        is_first = spans[0]["start_line"] == 1
        if is_first == proposal_first:
            data["candidates"] = [
                dict(
                    candidate_id="c1",
                    term="t",
                    summary="first",
                    section_id=spans[0]["section_id"],
                    start_line=spans[0]["start_line"],
                    end_line=spans[0]["start_line"],
                    proposed_column=secret,
                )
            ]
        else:
            data["mentions"][0]["summary_claim"] = impact_tpl.format(s=secret)
            data["candidates"] = [
                dict(
                    candidate_id="c2",
                    term="t",
                    summary=impact_tpl.format(s=secret),
                    section_id=spans[0]["section_id"],
                    start_line=spans[0]["start_line"],
                    end_line=spans[0]["start_line"],
                )
            ]
            data["business_questions"] = [
                dict(
                    question_id="q1",
                    category="definition",
                    question="Which rule?",
                    impact=impact_tpl.format(s=secret),
                    left_line=spans[0]["start_line"],
                    left_quote=spans[0]["text"].splitlines()[0],
                    right_line=spans[-1]["end_line"],
                    right_quote=spans[-1]["text"].splitlines()[-1],
                )
            ]
        return data

    g.extract = extract
    body = (
        "First gross "
        + ("a" * 100)
        + "\nFirst net "
        + ("c" * 100)
        + "\nSecond gross "
        + ("b" * 100)
        + "\nSecond net"
    )
    url = upload(client, body)
    tid = url.split("/")[-1]
    real_cross = semantic_migration._cross_piece
    interrupted = False

    def stop_once(*args, **kwargs):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise Superseded
        return real_cross(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(semantic_migration, "_cross_piece", stop_once)
        mid = client.post(url + "/run").json()["data"]
    assert mid["status"] == "migrating"
    calls_before_resume = len(g.calls)
    resumed = client.post(url + "/run").json()["data"]
    assert resumed["stage"] == "verify_warning" and not resumed["requires_human_review"]
    assert len(g.calls) == calls_before_resume + 2
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        audit = json.loads(row.verification_payload_json)
        stored = [
            c.response_json or ""
            for c in db.scalars(select(ZoneAMigrationCall).filter_by(task_id=tid))
        ]
    assert not audit["business_questions"]
    assert any(d["code"] == "FABRICATED_MAPPING_BLOCKED" for d in audit["verification_diffs"])
    assert secret not in json.dumps(audit, ensure_ascii=False)
    assert all(secret not in raw and "proposed_column" not in raw for raw in stored)
    detail = client.get(ZONE + "/documents/" + resumed["doc_id"]).json()["data"]
    assert not detail["business_questions"] and secret not in json.dumps(detail, ensure_ascii=False)


def test_frozen_semantic_plan_before_first_call(env, monkeypatch):
    client, settings, g = env
    url = upload(client, "A definition.") + "/run"
    task = _stop_before_first_call(monkeypatch, client, url, "invoke_call")
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, task["task_id"]).batch_plan_sha256
        assert not db.scalar(select(ZoneAMigrationCall).filter_by(task_id=task["task_id"]))
    settings.stage1_verification_protocol = "legacy"
    assert client.post(url).json()["data"]["stage"] == "staged_candidate"
    assert [s for s, _, _ in g.calls] == [
        "extract",
        "inventory_w1",
        "inventory_w1",
        "audit_w1",
        "audit_w1",
    ]


def test_changed_semantic_policy_is_fenced(env):
    client, settings, g = env
    g.mode = "timeout"
    task, _ = run(env)
    url = ZONE + "/migration-tasks/" + task["task_id"]
    assert (
        client.post(
            url + "/retry", params={"reconciled_call_id": task["outstanding_call_id"]}
        ).status_code
        == 200
    )
    settings.zone_a_disable_thinking_models = {MODELS[1]}
    failed = client.post(url + "/run").json()["data"]
    assert failed["error_code"] == "BATCH_PLAN_CHANGED"
    assert len(g.calls) == 4


@pytest.mark.parametrize("problem", ["legacy", "implicit_legacy", "missing_verifier", "budget"])
def test_upload_rejects_unready_plan_before_enqueue(env, problem):
    client, settings, gateway = env
    if problem == "budget":
        del settings.platform_model_budgets[MODELS[2]]
    elif problem == "missing_verifier":
        assert client.put(
            "/api/v1/admin/platform-sk", json={"secondary_verify_model": ""}
        ).is_success
    else:
        settings.stage1_verification_protocol = "legacy"
        if problem == "implicit_legacy":
            settings.app_env = "development"
            settings.model_fields_set.discard("stage1_verification_protocol")
    response = client.post(
        ZONE + "/documents", files=[("files", ("a.md", b"Sales", "text/markdown"))]
    )
    assert response.status_code == 412
    with Session(client.app.state.engine) as db:
        assert db.scalar(select(ZoneAMigrationTask)) is None
    assert not gateway.calls


def test_duplicate_and_invalid_upload_do_not_require_model_policy(env):
    client, settings, gateway = env
    files = [("files", ("valid.md", b"Sales", "text/markdown"))]
    assert client.post(ZONE + "/documents", files=files).is_success
    settings.stage1_verification_protocol = "legacy"
    response = client.post(
        ZONE + "/documents", files=[*files, ("files", ("bad.md", b"", "text/markdown"))]
    )
    duplicate, failed = response.json()["data"]["items"]
    assert duplicate["outcome"] == "duplicate"
    assert failed["outcome"] == "failed" and failed["error_code"] != "MODEL_POLICY_INVALID"
    assert not gateway.calls


def test_missing_second_verifier_fails_before_call_and_can_resume(env):
    client, _, gateway = env
    url = upload(client, "A definition.") + "/run"
    assert (
        client.put("/api/v1/admin/platform-sk", json={"secondary_verify_model": ""}).status_code
        == 200
    )
    blocked = client.post(url)
    assert blocked.status_code == 412 and blocked.json()["code"] == "MODEL_POLICY_INVALID"
    assert not gateway.calls
    second(client)
    retry = client.post(url.removesuffix("/run") + "/retry")
    assert retry.status_code == 200, retry.text
    assert client.post(url).json()["data"]["stage"] == "staged_candidate"
    assert [m for s, m, _ in gateway.calls if s == "audit_w1"] == list(MODELS[1:])


def test_missing_budget_fails_before_network(env):
    client, settings, g = env
    url = upload(client, "A definition")
    del settings.platform_model_budgets[MODELS[1]]
    response = client.post(url + "/run")
    assert response.status_code == 412 and response.json()["code"] == "MODEL_WINDOW_UNKNOWN"
    assert not g.calls
    with Session(client.app.state.engine) as db:
        task = db.get(ZoneAMigrationTask, url.split("/")[-1])
        assert task.failure_stage == "plan" and task.status == "failed"


def test_dense_wave_utf8_limit(env):
    run(env, "\n\n".join("字" * 500 for _ in range(4)))
    for prefix, sizes in (("inventory_", [4]), ("audit_", [3, 1])):
        groups = [p["sources"] for stage, _, p in env[2].calls if stage.startswith(prefix)]
        assert [len(group) for group in groups] == sizes * 2


@pytest.mark.parametrize("input_limit", [5800, 6800])
def test_paraphrase_and_smaller_waves(env, input_limit):
    _, settings, g = env
    settings.platform_model_budgets[MODELS[1]] = BUDGET.model_copy(
        update=dict(audit_target_input=input_limit)
    )
    g.changes = dict(summary_claim="An amount of at least 100.0 qualifies. " * 15)
    task, audit = run(
        env, "\n".join(["# Qualified amount >= 100", "# 金额不低于100"] * 3 + ["# 金额至少100"])
    )
    # With the v3 schema, one complete audit request needs up to 6,616 bytes.
    if input_limit == 5800:
        assert task["stage"] == "failed" and task["error_code"] == "MODEL_WINDOW_EXCEEDED"
        assert not any(stage.startswith("audit") for stage, _, _ in g.calls)
        return
    assert task["stage"] == "staged_candidate", task
    assert len(audit["verified_mentions"]) == 7
    sizes = [
        len(p["sources"])
        for stage, model, p in g.calls
        if stage.startswith("audit") and model == MODELS[1]
    ]
    assert max(sizes) < 3


@pytest.mark.parametrize("count", [16, 17])
def test_prepare_plan_span_limit(env, count):
    run(env, "\n".join(f"# Sales group {i}" for i in range(count)))
    sizes = [len(p["sources"]) for stage, _, p in env[2].calls if stage == "extract"]
    assert sum(sizes) == count
    assert max(sizes) <= 16
    assert len(sizes) == (1 if count == 16 else 2)


def test_table_chunks_and_blank_gaps_have_unique_owners():
    from semantica_agent.modules.documents.batches import Piece
    from semantica_agent.modules.documents.semantic_spans import group_spans, source_payload

    texts = ["Intro", "", "| Name | Unit |", "|---|---|", *["| Sales | 元 |"] * 13, "", "End"]
    lines = [
        dict(line_no=n, text=t, section_id="s1" if n < len(texts) else "s2")
        for n, t in enumerate(texts, 1)
    ]
    piece = Piece(lines, [])
    spans = group_spans(piece, 1)
    assert [r for s in spans for r in s.lines] == lines
    assert all(len({r["section_id"] for r in s.lines}) == 1 for s in spans)
    assert len(spans) == 2 and source_payload(piece, spans)["context"] == []


@pytest.mark.parametrize(
    "changes,code",
    [
        (
            dict(
                statement_type="process",
                mention_role="context",
                triage_category="SCENARIO_CONTEXT",
                conditions=["active"],
            ),
            "CLASSIFICATION_LOSS",
        ),
        (dict(unresolved_terms=["other"]), "UNRESOLVED_REFERENCE"),
    ],
)
def test_deterministic_defects_cannot_be_voted_away(env, changes, code):
    env[2].changes = changes
    task, audit = run(env)
    assert task["stage"] == "verify_warning"
    assert audit["verification_diffs"][0]["code"] == code
    assert audit["semantic_audit"]["repair_attempted"]


def test_table_mapping_requires_the_exact_candidate_rows():
    from semantica_agent.modules.documents.batches import Piece
    from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
    from semantica_agent.modules.documents.semantic_spans import group_spans

    piece = Piece(
        [
            dict(line_no=1, section_id="s", text=TABLE),
            dict(line_no=2, section_id="s", text=COLUMN),
        ],
        [],
    )
    spans = group_spans(piece, 1)
    gateway = Gateway()
    gateway.mode = "mapping"
    response = Stage1ExtractResponse.model_validate(
        gateway.extract([s.wire() for s in spans], "extract")
    )
    response.validate_sources(spans)
    assert not response.sanitize(spans, "warehouse")[1]
    response.candidates[0].end_line = 1
    candidates, blocked, rejected = response.sanitize(spans, "warehouse")
    assert blocked and candidates[0]["physical_mapping_blocked"]
    from semantica_agent.modules.documents.semantic_extraction import MAPPING_FIELDS

    assert rejected == {COLUMN}
    assert not any(k in candidates[0] for k in MAPPING_FIELDS)
    assert TABLE not in str(blocked) and COLUMN not in str(blocked)


def extraction(text):
    from semantica_agent.modules.documents.batches import Piece
    from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
    from semantica_agent.modules.documents.semantic_spans import group_spans

    piece = Piece(
        [dict(line_no=i, section_id="s", text=t) for i, t in enumerate(text.splitlines(), 1)], []
    )
    spans = group_spans(piece, 1)
    return spans, Stage1ExtractResponse.model_validate(
        Gateway().extract([s.wire() for s in spans], "extract")
    )


@pytest.mark.parametrize(
    "text,field",
    [
        (f"{TABLE} prefix_{COLUMN} = 10", "proposed_column"),
        (f"{TABLE} {COLUMN} = 100", "proposed_predicate"),
        (f"{TABLE}_suffix {COLUMN} = 10", "proposed_table_ref"),
    ],
)
def test_mapping_boundaries(text, field):
    spans, response = extraction(text)
    g = Gateway()
    g.mode = "mapping"
    data = g.extract([spans[0].wire()], "extract")
    data["candidates"][0]["proposed_predicate"] = " = 10 "
    result = type(response).model_validate(data).sanitize(spans, "warehouse")
    assert result[1] and field in result[1][0]["message"]
    assert not any(k.startswith("proposed_") for k in result[0][0])


@pytest.mark.parametrize(
    "field,value", [("impact", COLUMN.upper()), ("question", TABLE), ("impact", "primary key")]
)
def test_mapping_cannot_escape_through_questions(env, field, value):
    g = env[2]
    extract = g.extract

    def unsafe(spans, stage):
        g.mode = "mapping"
        data = extract(spans, stage)
        g.mode = "question"
        data["business_questions"] = extract(spans, stage)["business_questions"]
        data["business_questions"][0][field] = value
        return data

    g.extract = unsafe
    _, audit = run(env, "Use gross\nUse net")
    assert not audit["business_questions"]
    assert (
        value.casefold()
        not in str(audit["verification_diffs"] + audit["pending_verification_items"]).casefold()
    )


def test_rejected_value_matching_diagnostic_label_is_redacted(env):
    g = env[2]
    g.mode = "mapping"
    extract = g.extract

    def collide(spans, stage):
        data = extract(spans, stage)
        data["candidates"][0]["proposed_column"] = "proposed_column"
        return data

    g.extract = collide
    _, audit = run(env)
    expected = "存在未确认的映射或业务口径待核实，请核对原文"
    assert audit["verification_diffs"][0]["message"] == expected
    assert audit["pending_verification_items"][0]["reason"] == expected


@pytest.mark.parametrize(
    "text", ["x >= 10", "禁止使用", "NOT IN (1)", "SUM(x)", "x = a × b", "2025-01-01 to 2025-02-01"]
)
def test_skip_and_narrative_cannot_hide_rules(text):
    spans, response = extraction(text)
    mention = response.mentions[0]
    mention.statement_type, mention.mention_role, mention.triage_category = (
        "process",
        "context",
        "SCENARIO_CONTEXT",
    )
    mention.summary_claim = "description"
    mention.conditions = [text]
    assert "CLASSIFICATION_LOSS" in {d.code for d in response.deterministic(spans)["p1_s1"]}
    row = response.source_coverage[0]
    row.disposition, row.skip_reason, row.mention_ids = "SKIPPED_NON_SEMANTIC", "layout", []
    response.mentions.clear()
    response.validate_sources(spans)
    assert not response.deterministic(spans)["p1_s1"]


@pytest.mark.parametrize(
    "predicate,text,expected",
    [
        ("= 10", ">= 10", False),
        ("x = 10", "x = 10.5", False),
        ("x = 10", "where x = 10 and y = 2", True),
    ],
)
def test_predicate_boundaries(predicate, text, expected):
    from semantica_agent.modules.documents.semantic_extraction import _matches

    assert _matches(predicate, text) is expected


def test_rejected_identifier_in_qualified_question():
    from semantica_agent.modules.documents.semantic_extraction import safe_question

    assert not safe_question({"question": f"{TABLE}.{COLUMN}."}, {COLUMN})


def test_unsafe_question_alone_blocks(env):
    g = env[2]
    g.mode = "question"
    extract = g.extract

    def unsafe(spans, stage):
        data = extract(spans, stage)
        data["business_questions"][0]["impact"] = "primary key " + COLUMN
        return data

    g.extract = unsafe
    task, audit = run(env, "Use gross\nUse net")
    assert task["stage"] == "verify_warning" and not task["candidate_manifest_sha256"]
    assert not audit["business_questions"] and COLUMN not in str(audit)
    assert audit["verification_diffs"][0]["code"] == "FABRICATED_MAPPING_BLOCKED"


def test_source_skip_has_no_lexical_override():
    spans, response = extraction("仅限会员")
    row = response.source_coverage[0]
    row.disposition, row.skip_reason, row.mention_ids = "SKIPPED_NON_SEMANTIC", "layout", []
    response.mentions.clear()
    assert not response.deterministic(spans)[row.source_id]


def test_clean_reference_and_summary_restrictions():
    spans, response = extraction("详见 other.md")
    m = response.mentions[0]
    m.statement_type = "reference"
    m.triage_category, m.mention_role = "SCENARIO_CONTEXT", "context"
    assert not response.deterministic(spans)["p1_s1"]
    m.exceptions = ["other"]
    issue = response.deterministic(spans)["p1_s1"][0]
    assert issue.code == "CLASSIFICATION_LOSS"
    assert "substantive route" in issue.detail
    m.exceptions.clear()
    m.statement_type = "scenario"
    m.effective_to = "2026-01-01"
    assert response.deterministic(spans)["p1_s1"][0].code == "CLASSIFICATION_LOSS"
    m.statement_type, m.triage_category, m.mention_role = "boundary", "DEFINITIONAL", "boundary"
    route_issue = response.deterministic(spans)["p1_s1"][0]
    assert route_issue.code == "CLASSIFICATION_LOSS"
    assert route_issue.claim_id == m.mention_id
    assert "mention_role=boundary_patch" in route_issue.detail


def test_repair_merge_rekeys_colliding_ids():
    from semantica_agent.modules.documents.batches import Piece
    from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
    from semantica_agent.modules.documents.semantic_spans import group_spans

    lines = [
        dict(line_no=1, text="First rule.", section_id="s1"),
        dict(line_no=2, text="", section_id="s1"),
        dict(line_no=3, text="Second rule.", section_id="s2"),
    ]
    spans = group_spans(Piece(lines, []), 1)
    g = Gateway()
    first = g.extract([spans[0].wire()], "extract")
    second_raw = g.extract([spans[1].wire()], "repair")
    first["mentions"][0]["mention_id"] = second_raw["mentions"][0]["mention_id"] = "m1"
    first["source_coverage"][0]["mention_ids"] = second_raw["source_coverage"][0]["mention_ids"] = [
        "m1"
    ]
    first["candidates"] = [
        dict(
            candidate_id="c1",
            term="First",
            summary="First rule.",
            section_id="s1",
            start_line=1,
            end_line=1,
        )
    ]
    second_raw["candidates"] = [
        dict(
            candidate_id="c1",
            term="Second",
            summary="Second rule.",
            section_id="s2",
            start_line=3,
            end_line=3,
        )
    ]
    accepted = Stage1ExtractResponse.model_validate(first)
    patch = Stage1ExtractResponse.model_validate(second_raw)
    merged = accepted.merge(patch)
    merged.validate_sources(spans)
    assert [m.mention_id for m in merged.mentions] == ["m1", "rm1"]
    assert [c.candidate_id for c in merged.candidates] == ["c1", "rc1"]
    assert merged.source_coverage[1].mention_ids == ["rm1"]


def test_temporal_and_enum_routes():
    spans, response = extraction("value")
    m = response.mentions[0]
    m.triage_category = "DISCUSSION_OR_TEMPORAL"
    for m.effective_from, m.applicable_scope in [(None, "scope"), ("2025-01-01", "")]:
        assert "TEMPORAL_DRIFT" in {d.code for d in response.deterministic(spans)["p1_s1"]}
    m.triage_category, m.effective_from = "DEFINITIONAL", None
    m.statement_type, m.mention_role = "enum", "enum_dict"
    assert not type(response).model_validate(response.model_dump()).deterministic(spans)["p1_s1"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("## 3. Section", {(Decimal("3"), "")}),
        ("1. Rule text", {(Decimal("1"), "")}),
        ("10、20 为允许值", {(Decimal("10"), ""), (Decimal("20"), "")}),
        ("10、 20 为允许值", {(Decimal("10"), ""), (Decimal("20"), "")}),
        ("##\n100 units", {(Decimal("100"), "")}),
        ("2025-01-01 to 2025-05-01", {"2025-01-01", "2025-05-01"}),
    ],
)
def test_markdown_literals(text, expected):
    from semantica_agent.modules.documents.semantic_extraction import _literals

    assert _literals(text) == expected


@pytest.mark.parametrize(
    "kind,src,claim,code",
    [
        ("FILTER", "Amount >= 100", "Amount >= 100", None),
        ("FILTER", "Amount >= 100", "Amount >= 1000", "MISSING_OBLIGATION"),
        ("NEGATION", "Except refunds", "All sales included", "NEGATION_INVERSION"),
        ("NEGATION", "Not eligible", "eligible", "NEGATION_INVERSION"),
        ("FORMULA", "price × quantity", "price + quantity", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "a - b", "b - a", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "a / b", "b ÷ a", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "甲除以乙", "乙 / 甲", "FORMULA_OR_UNIT_DRIFT"),
        ("FILTER", "仅统计有效记录", "仅统计记录", "CONDITION_OMISSION"),
        (
            "CONDITION",
            "Only active customers qualify",
            "Only customers qualify",
            "CONDITION_OMISSION",
        ),
        ("FORMULA", "a - b", "a / b", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "a-1", "a+1", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "a ÷ b + c", "a / b × c", "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "甲乘乙除以丙加丁减戊", "甲 * 乙 / 丙 + 丁 - 戊", None),
        ("FILTER", "Only prepaid entries qualify", "Prepaid entries qualify", None),
        ("FORMULA", "2025-01-01 METRIC-001 a × b", "2025-01-01 METRIC-001 a * b", None),
        ("CONDITION", "Only active customers qualify", "Customers qualify", "CONDITION_OMISSION"),
        ("NEGATION", "Exclude refunds", "Include refunds", "NEGATION_INVERSION"),
        ("EXCEPTION", "排除退款", "计入退款", "NEGATION_INVERSION"),
    ],
)
def test_obligation_preservation(kind, src, claim, code):
    from types import SimpleNamespace

    from semantica_agent.modules.documents.semantic_extraction import trace_defects

    _, response = extraction(claim)
    m = response.mentions[0]
    m.exceptions = ["other"]
    inventory = SimpleNamespace(
        obligations=[
            SimpleNamespace(
                id="o",
                kind=kind,
                source_span=src,
                polarity="REQUIRED",
                value_or_operator={
                    "仅统计有效记录": "有效",
                    "Only active customers qualify": "active",
                }.get(src),
            )
        ]
    )
    vote = SimpleNamespace(
        dispositions=[
            SimpleNamespace(disposition="COVERED", obligation_id="o", claim_ids=[m.mention_id])
        ]
    )
    codes = {d.code for d in trace_defects(inventory, vote, {m.mention_id: m})}
    assert code in codes if code else not codes


def test_covered_obligation_needs_more_than_redaction_markers():
    from semantica_agent.modules.documents.semantic_extraction import (
        REDACTED_MAPPING,
        trace_defects,
    )
    from semantica_agent.semantic_audit.contracts import (
        SourceAuditVerdict,
        SourceObligationInventory,
    )

    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[dict(id="o", kind="FACT", source_span="sales", polarity="REQUIRED")],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=["a", "b", "c"])],
    )
    template = extraction("sales")[1].mentions[0]
    for values in product((REDACTED_MAPPING, "sales"), repeat=3):
        claims = {
            key: template.model_copy(update=dict(mention_id=key, summary_claim=value))
            for key, value in zip("abc", values, strict=True)
        }
        expected = [] if "sales" in values else ["MISSING_OBLIGATION"]
        assert [d.code for d in trace_defects(inventory, vote, claims)] == expected
        assert not list(trace_defects(inventory, vote, claims, legacy=True))


@pytest.mark.parametrize("target", ["p1_s2", "p1_s4"])
@pytest.mark.parametrize("repair", ["none", "drop", "replace"])
def test_question_evidence_across_waves_and_repair(env, repair, target):
    g = env[2]
    original = g.extract

    def extract(spans, stage):
        g.mode = "question"
        data = original(spans, stage)
        q = data["business_questions"][0]
        q.update(left_line=3, right_line=7)
        if repair != "none":
            g.mode = ""
            if stage == "repair":
                if repair == "drop":
                    data["business_questions"] = []
                else:
                    q.update(impact="new impact")
        return data

    original_call = g.call_semantic_stage

    def call(**kwargs):
        answer = original_call(**kwargs)
        if repair != "none" and kwargs["stage"].startswith("audit_w"):
            line = 3 if target == "p1_s2" else 7
            for vote in answer["verdicts"]:
                if vote["source_id"] == target:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[
                            dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[line, line]))
                        ],
                        repair_hints=["check"],
                    )
        return answer

    g.call_semantic_stage = call
    g.extract = extract
    task, audit = run(env, "# one\n\n# Use gross\n\n# three\n\n# Use net")
    assert task["stage"] in {"staged_candidate", "verify_warning"}, task
    requests = {stage: p for stage, _, p in g.calls}
    assert not requests["audit_w1"].get("questions")
    assert requests["audit_w2"]["questions"]
    assert requests["audit_w2"]["question_evidence_lines"] == [[3, "# Use gross"]]
    if repair != "none":
        assert requests["repair"]["current"]["questions"]
        other = [3, "# Use gross"] if target == "p1_s4" else [7, "# Use net"]
        assert requests["repair"]["readonly"][0]["rows"] == [other]
        assert requests["repair"]["sources"][0]["id"] == target
        assert bool(requests["audit_repair_w1"].get("questions")) == (repair == "replace")
        assert {s["id"] for s in requests["audit_repair_w1"]["sources"]} == {"p1_s2", "p1_s4"}
        assert "check" in requests["repair"]["targets"][0]["hints"]
    assert task["stage"] == ("staged_candidate" if repair == "drop" else "verify_warning")
    assert [q["impact"] for q in audit["business_questions"]] == {
        "none": ["Totals differ"],
        "drop": [],
        "replace": ["new impact"],
    }[repair]


def test_duplicate_question_rejected():
    spans, result = extraction("Use gross\nUse net")
    g = Gateway()
    g.mode = "question"
    data = g.extract([spans[0].wire()], "extract")
    data["business_questions"] *= 2
    with pytest.raises(ValueError):
        type(result).model_validate(data).validate_sources(spans)


def test_fenced_piece_and_wide_header():
    from semantica_agent.modules.documents.semantic_spans import group_spans, partition

    def split(texts, limit):
        lines = [dict(line_no=i, text=t, section_id="s") for i, t in enumerate(texts, 1)]
        return partition(
            lines,
            [dict(section_id="s", start_line=1, title="正文", level=1)],
            limit,
            lambda *args: None,
        )

    pieces = split(["```", "x" * 240, "# inside", "| a |", "|---|", "```"], 250)
    assert len(pieces) == 2
    spans = group_spans(pieces[1], 2)
    assert len(spans) == 1 and spans[0].end_line == 6
    header = "|" + "x" * 600 + "|"
    pieces = split([header, "|---|", *["| a |"] * 9], 603)
    assert pieces[0].lines[0]["text"] == header
    assert pieces[1].context[0]["text"] == header[-512:]


@pytest.mark.parametrize("input_limit", [8000, 8500])
def test_cross_piece_budget_and_shared_evidence(env, input_limit):
    _, settings, g = env
    settings.zone_a_max_batch_bytes = 1024
    settings.platform_model_budgets[MODELS[1]] = BUDGET.model_copy(
        update=dict(audit_target_input=input_limit)
    )
    texts = ["sales " + chr(97 + i) * 650 for i in range(5)]
    task, audit = run(env, "\n\n".join(texts))
    # Interior pieces carry both neighbors. Their audit is over 8,000 bytes.
    if input_limit == 8000:
        assert task["stage"] == "failed" and task["error_code"] == "MODEL_WINDOW_EXCEEDED"
        assert not any(stage.startswith("cross_piece_audit") for stage, _, _ in g.calls)
        return
    assert task["stage"] == "staged_candidate", task
    waves = [
        (stage, p)
        for stage, model, p in g.calls
        if stage.startswith("cross_piece_audit") and model == MODELS[1]
    ]
    assert [stage for stage, _ in waves] == [f"cross_piece_audit_w{i}" for i in range(16, 26)]
    assert [(stage, p["pieces"]) for stage, p in waves] == [
        (stage, p["pieces"])
        for stage, model, p in g.calls
        if stage.startswith("cross_piece_audit") and model == MODELS[2]
    ]
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.documents.snapshots import candidate_bytes

    with Session(env[0].app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        assert candidate_bytes(db, row.project_id, row.task_id)
        for role in ("verifier_2", "verifier_1"):
            del audit["semantic_audit"]["verifier_verdicts"][role]["doc_cross_piece_w10"]
            row.verification_payload_json = json.dumps(audit)
            with pytest.raises(AppError, match="导入清单"):
                candidate_bytes(db, row.project_id, row.task_id)
    assert {
        t
        for _, p in waves
        for piece in p["pieces"]
        for s in piece["sources"]
        for _, t in s["rows"]
        if t
    } == set(texts)
    assert {
        m["claim"].strip()
        for _, p in waves
        for piece in p["pieces"]
        for s in piece["sources"]
        for m in s["claims"]
    } == set(texts)


def test_bounded_cross_piece_nonadjacent_contradiction(env):
    _, settings, g = env
    settings.zone_a_max_batch_bytes = 1024
    settings.platform_model_budgets[MODELS[1]] = BUDGET.model_copy(
        update=dict(audit_target_input=8500)
    )
    settings.platform_model_budgets[MODELS[2]] = settings.platform_model_budgets[MODELS[1]]
    gateway = g.call_semantic_stage
    pairs = set()

    def compare(stage, payload, **kwargs):
        if stage.startswith("cross_piece_audit"):
            pair = tuple(p["piece_number"] for p in payload["pieces"])
            pairs.add(pair)
            g.mode = "cross" if pair == (2, 4) else ""
        return gateway(stage=stage, payload=payload, **kwargs)

    g.call_semantic_stage = compare
    texts = [
        s + " " + "a" * 650 for s in ("Scope", "Only A qualifies", "Details", "Only B qualifies")
    ]
    task, audit = run(env, "\n\n".join(texts))
    assert (2, 4) in pairs
    assert len(pairs) == 6 and all(len(pair) == 2 for pair in pairs)
    assert task["stage"] == "verify_warning" and audit["verification_diffs"]


def test_cross_piece_minimum_fails_at_runtime():
    from semantica_agent.modules.documents.semantic_migration import _cross_requests
    from semantica_agent.modules.operations.model_policy import ModelSpec

    model = ModelSpec("verifier_1", MODELS[1], BUDGET, False, 65536)
    units = [(extraction("x")[0][0], dict(claims=["x" * BUDGET.audit_input_limit]))]
    with pytest.raises(DualModelCallError) as exc:
        list(_cross_requests(model, [(1, units), (2, [])], [(0, 1)]))
    assert (exc.value.stage, exc.value.code) == ("cross_piece_audit", "MODEL_WINDOW_EXCEEDED")


def test_preflight_second_model(env):
    client, settings, g = env
    second(client)
    settings.platform_model_budgets[MODELS[2]] = BUDGET.model_copy(
        update=dict(audit_target_input=100)
    )
    task, _ = run(env)
    assert task["error_code"] == "MODEL_WINDOW_EXCEEDED" and not g.calls


@pytest.mark.parametrize("audit,disable", [(True, False), (False, True)])
def test_wire(monkeypatch, audit, disable):
    params = dict(
        model=MODELS[1],
        budget=BUDGET,
        system_prompt="audit",
        payload={"text": "销售"},
        audit=audit,
        disable_thinking=disable,
    )
    raw = serialize_semantic_request(**params)
    body = json.loads(raw)
    assert body["max_tokens"] == (4000 if audit else 8000)
    assert ("thinking" in body) == disable and "reasoning_effort" not in body

    answer = {"quote": "```text\nprice × units\n```"}

    def send(req, **kwargs):
        assert req.data == raw
        envelope = {"choices": [{"message": {"content": json.dumps(answer)}}]}
        return BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr("urllib.request.urlopen", send)
    assert (
        HttpPlatformDualModelClient().call_semantic_stage(
            stage="audit",
            base_url="https://gateway.example",
            api_key=token_hex(),
            call_id="request",
            **params,
        )
        == answer
    )


@pytest.mark.parametrize(
    "response,code",
    [
        (408, "UNREACHABLE"),
        (503, "UNREACHABLE"),
        (400, "HTTP_ERROR"),
        (b"[]", "INVALID_RESPONSE"),
        (b"\xff", "INVALID_RESPONSE"),
        (b'{"choices":[{"finish_reason":"content_filter"}]}', "INVALID_RESPONSE"),
        (b'{"choices":[{"message":{"content":"{"}}]}', "INVALID_JSON"),
        *[
            (json.dumps({"choices": [{"message": {"content": raw}}]}).encode(), "INVALID_JSON")
            for raw in ("```json\n{}\n```", '{"sources":[],"sources":[]}', '{"value":NaN}')
        ],
        (b'{"choices":[{"finish_reason":"length"}]}', "OUTPUT_LIMIT"),
        (b'{"choices":[{}],"usage":{"completion_tokens":4001}}', "MODEL_USAGE_OVERRUN"),
    ],
)
def test_wire_errors(monkeypatch, response, code):
    def send(req, **kwargs):
        if isinstance(response, int):
            raise HTTPError(req.full_url, response, "error", {}, None)
        return BytesIO(response)

    monkeypatch.setattr("urllib.request.urlopen", send)
    with pytest.raises(DualModelCallError) as error:
        HttpPlatformDualModelClient().call_semantic_stage(
            stage="inventory",
            base_url="https://gateway.example",
            api_key=token_hex(),
            call_id="request",
            model=MODELS[1],
            budget=BUDGET,
            system_prompt="inventory",
            payload={},
            audit=True,
        )
    assert error.value.code == (code if code.startswith("MODEL_") else "MIGRATION_MODEL_" + code)


@pytest.mark.parametrize("wire,content", [(32, 1024), (1024, 10)])
def test_bounded_completion(monkeypatch, wire, content):
    class Response(BytesIO):
        def read(self, size=-1):
            assert size == wire + 1
            return super().read(size)

    body = json.dumps(dict(choices=[dict(message=dict(content='{"x":"汉字"}'))])).encode()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(body))
    with pytest.raises(DualModelCallError) as error:
        HttpPlatformDualModelClient().call_semantic_stage(
            stage="audit",
            base_url="https://gateway.example",
            api_key=token_hex(),
            call_id="request",
            model=MODELS[1],
            budget=BUDGET.model_copy(update=dict(audit_response_bytes=content)),
            system_prompt="audit",
            payload={},
            audit=True,
            wire_limit=wire,
        )
    assert error.value.code == "MIGRATION_MODEL_OUTPUT_LIMIT"


@pytest.mark.parametrize("incomplete", [False, True])
def test_short_read_requires_reconciliation(env, monkeypatch, incomplete):
    class Response(BytesIO):
        headers = {"Content-Length": "500"}

        def read(self, size=-1):
            if incomplete:
                raise IncompleteRead(b"x" * 20, 480)
            return super().read(size)

    client = env[0]
    gateway = client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(b"x" * 20))
    with pytest.raises(DualModelCallError) as error:
        gateway.call_semantic_stage(
            stage="extract",
            base_url="https://gateway.example",
            api_key=token_hex(),
            call_id="request",
            model=MODELS[0],
            budget=BUDGET,
            system_prompt="extract",
            payload={},
            audit=False,
        )
    assert error.value.code == "MIGRATION_MODEL_UNREACHABLE"
    task, _ = run(env)
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN" and task["outstanding_call_id"]
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationCall, task["outstanding_call_id"]).state == "unknown"


def test_validation_diagnostics_survive_retry(env):
    from semantica_agent.modules.documents.checkpoints import Checkpoints

    client, _, gateway = env
    gateway.changes = {"statement_type": "private_response"}
    extract = gateway.extract

    def bounded_extract(spans, stage):
        if len(gateway.calls) > 2:
            pytest.fail("validation retry allowance exceeded")
        return extract(spans, stage)

    gateway.extract = bounded_extract
    task, _ = run(env, "private document fragment")
    assert task["error_code"] == "MODEL_RESPONSE_INVALID"
    assert task["error_detail"] == "模型响应不完整"
    with Session(client.app.state.engine) as db:
        first, last = db.scalars(select(ZoneAMigrationCall).order_by(ZoneAMigrationCall.created_at))
        diagnostic = {"reason": "schema:literal_error:sources.claims.type"}
        marker = {"invalid_response_retry_attempt": task["attempt_count"]}
        retry, terminal = json.loads(first.response_json), json.loads(last.response_json)
        assert retry["kind"] == "validation_retry" and terminal["kind"] == "terminal"
        assert retry["diagnostic"] == terminal["diagnostic"] == diagnostic
        assert marker.items() <= retry.items()
        assert retry["accounting"] == terminal["accounting"]
        checks = Checkpoints(None, first.task_id, task["attempt_count"], "")
        for extra in ({}, {"diagnostic": diagnostic}):
            first.response_json = json.dumps({**marker, **extra})
            assert checks._validation_retry_used(
                db, first.batch_number, first.stage, first.role, first.request_sha256
            )
        first.error_code = "MIGRATION_MODEL_INVALID_JSON"
        for extra in ({}, {"diagnostic": {"reason": "invalid_json"}}):
            first.response_json = json.dumps(
                {"invalid_json_retry_attempt": checks.attempt, **extra}
            )
            assert checks._retry_used(db)


@pytest.fixture
def semantic_logs(monkeypatch, caplog):
    import logging

    from semantica_agent.modules.documents import migrator

    logger = logging.Logger(migrator.__name__)
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(migrator, "logger", logger)
    return caplog


@pytest.mark.parametrize(
    "limit", ["wire_bytes", "finish_reason_length", "completion_tokens", "content_bytes"]
)
def test_persist_output_limit_diagnostics(env, monkeypatch, semantic_logs, limit):
    client = env[0]
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    private = "private model text"
    content = private + ("x" * BUDGET.response_byte_limit if limit == "content_bytes" else "")
    finish = "length" if limit == "finish_reason_length" else "stop"
    tokens = BUDGET.output + 1 if limit == "completion_tokens" else 5
    raw = json.dumps(
        dict(
            choices=[
                dict(finish_reason=finish, message=dict(content=content, reasoning_content=private))
            ],
            usage=dict(
                prompt_tokens=3,
                completion_tokens=tokens,
                completion_tokens_details=dict(reasoning_tokens=2),
            ),
        )
    ).encode()
    if limit == "wire_bytes":
        raw += b" " * (2 * BUDGET.response_byte_limit)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: BytesIO(raw))
    task, _ = run(env, "private document fragment")
    overrun = limit == "completion_tokens"
    reason = "usage_overrun" if overrun else f"output_limit:{limit}"
    assert task["error_code"] == (
        "MODEL_USAGE_OVERRUN" if overrun else "MIGRATION_MODEL_OUTPUT_LIMIT"
    )
    with Session(client.app.state.engine) as db:
        call = db.scalars(select(ZoneAMigrationCall)).one()
        assert call.state == "failed" and call.error_code == task["error_code"]
        metrics = (
            {"wire_bytes": 2 * BUDGET.response_byte_limit + 1}
            if limit == "wire_bytes"
            else dict(
                wire_bytes=len(raw),
                content_bytes=len(content.encode()),
                finish_reason=finish,
                prompt_tokens=3,
                completion_tokens=tokens,
                reasoning_tokens=2,
            )
        )
        saved = json.loads(call.response_json)
        assert saved["_checkpoint"] == "stage1-call-v3" and saved["kind"] == "terminal"
        assert saved["accounting"]["input_upper"] > 0
        assert saved["accounting"]["output_reserved"] == BUDGET.output
        assert saved["diagnostic"] == {"reason": reason, "usage": metrics}
        (event,) = [r for r in semantic_logs.records if getattr(r, "call_id", None) == call.call_id]
        rendered = event.getMessage()
        assert f"reason_tag={reason}" in rendered
        assert f"call_id={call.call_id}" in rendered
        assert f"model={call.model_name}" in rendered
        assert event.reason_tag == reason and event.model == call.model_name
        assert metrics.items() <= vars(event).items()
        assert "private" not in rendered and "private" not in str(vars(event))


@pytest.mark.parametrize("nested", [False, True])
def test_semantic_usage_log(monkeypatch, semantic_logs, nested):
    import logging

    content = json.dumps({"private": "文档"}, ensure_ascii=False)
    counts = dict(reasoning_tokens=4)
    raw = json.dumps(
        dict(
            choices=[
                dict(
                    finish_reason="stop", message=dict(content=content, reasoning_content="private")
                )
            ],
            usage=dict(
                private="private",
                **(dict(completion_tokens_details=counts) if nested else counts),
            ),
        )
    ).encode()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: BytesIO(raw))
    assert HttpPlatformDualModelClient().call_semantic_stage(
        stage="extract",
        base_url="https://gateway.example",
        api_key=token_hex(),
        call_id="request",
        model=MODELS[0],
        budget=BUDGET,
        system_prompt="private",
        payload={},
    ) == json.loads(content)
    assert len(semantic_logs.records) == 1
    event = semantic_logs.records[0]
    rendered = event.getMessage()
    assert event.levelno == logging.INFO and event.reason_tag == "ok"
    assert "reason_tag=ok" in rendered and "reasoning_tokens=4" in rendered
    assert f"content_bytes={len(content.encode())}" in rendered
    assert event.content_bytes == len(content.encode()) and event.reasoning_tokens == 4
    assert "private" not in rendered and "private" not in str(vars(event))


def test_overrun_keeps_available_metrics_even_for_malformed_choices(monkeypatch, semantic_logs):
    client = HttpPlatformDualModelClient()
    aliases = ["input_tokens", "prompt_tokens", "output_tokens", "completion_tokens"]
    content = "private 内容"
    choice = dict(finish_reason="length", message=dict(content=content))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: BytesIO(raw))
    for key, choices in product(aliases, (None, [], [None], [choice])):
        usage = {key: 99, "private": content}
        raw = json.dumps(dict(usage=usage, choices=choices)).encode()
        with pytest.raises(DualModelCallError) as error:
            client._complete(
                "extract", "https://example.invalid", "", "id", b"{}", 4, semantic=True
            )
        assert error.value.code == "MODEL_USAGE_OVERRUN"
        name = "prompt_tokens" if key in aliases[:2] else "completion_tokens"
        metrics = {name: 99, "reasoning_tokens": 0, "wire_bytes": len(raw)}
        if choices == [choice]:
            metrics.update(finish_reason="length", content_bytes=len(content.encode()))
        assert error.value.diagnostic == {"reason": "usage_overrun", "usage": metrics}
    assert len(semantic_logs.records) == 16
    assert all("private" not in str(vars(event)) for event in semantic_logs.records)


def test_filtered_completion_has_no_retry(env, monkeypatch):
    client, _, _ = env
    client.app.state.zone_a_migration_client = HttpPlatformDualModelClient()
    reads = []

    def send(req, **kwargs):
        reads.append(req.data)
        return BytesIO(b'{"choices":[{"finish_reason":"content_filter"}]}')

    monkeypatch.setattr("urllib.request.urlopen", send)
    task, _ = run(env)
    assert task["error_code"] == "MIGRATION_MODEL_INVALID_RESPONSE" and len(reads) == 1


def test_json_allowance_survives_restart(env, monkeypatch):
    from dataclasses import replace

    from semantica_agent.modules.documents.checkpoints import Checkpoints

    client, _, g = env
    original = Checkpoints.invoke_call
    monkeypatch.setattr(
        Checkpoints, "invoke_call", lambda self, *a, **kw: original(replace(self), *a, **kw)
    )
    gateway = g.call_semantic_stage
    attempts = Counter()

    def malformed(stage, **kwargs):
        attempts[stage] += 1
        if attempts[stage] == 1:
            raise DualModelCallError(
                stage=stage, code="MIGRATION_MODEL_INVALID_JSON", message="invalid"
            )
        return gateway(stage=stage, **kwargs)

    g.call_semantic_stage = malformed
    task, _ = run(env)
    assert attempts == {"extract": 2, "inventory_w1": 1}
    assert task["error_code"] == "MIGRATION_MODEL_INVALID_JSON"
    with Session(client.app.state.engine) as db:
        row = db.scalar(select(ZoneAMigrationCall).filter_by(state="failed"))
        saved = json.loads(row.response_json)
        assert saved["invalid_json_retry_attempt"] == task["attempt_count"]
        assert saved["kind"] == "validation_retry" and saved["accounting"]["input_upper"] > 0


@pytest.mark.parametrize("state", ["unknown", "sent", "succeeded", "succeeded_without_id"])
def test_late_failure_cannot_erase_other_call(env, monkeypatch, state):
    from semantica_agent.modules.documents.checkpoints import Checkpoints

    client, _, g = env
    g.mode = "bad_quote"
    original = Checkpoints._failure

    def overlap(self, *args, **kwargs):
        error = original(self, *args, **kwargs)
        with self.factory.begin() as session:
            task = self.lock(session)
            call_id = self._send(session, task, 1, "audit_w1", "verifier_1", MODELS[1], "a" * 64)
            session.flush()
            if state.startswith("succeeded"):
                self._resolve(session, task, call_id, encoded="{}")
                if state == "succeeded_without_id":
                    error.call_id = None
            else:
                session.get(ZoneAMigrationCall, call_id).state = state
            if state == "sent":
                task.outstanding_call_id = None
        return error

    monkeypatch.setattr(Checkpoints, "_failure", overlap)
    task, _ = run(env)
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, task["task_id"])
        assert row.stage != "failed"
        if state == "unknown":
            assert row.outstanding_call_id == db.scalar(
                select(ZoneAMigrationCall.call_id).filter_by(state=state)
            )


def failed_semantic_task(env, monkeypatch, *, replacement=False):
    from semantica_agent.modules.documents import semantic_migration

    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = False
    original = gateway.call_semantic_stage

    def fail_audit(*, stage, **kwargs):
        if stage == "audit_w1":
            raise DualModelCallError(stage=stage, code="MIGRATION_MODEL_HTTP_ERROR", message="400")
        return original(stage=stage, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gateway, "call_semantic_stage", fail_audit)
        if replacement:
            patch.setitem(semantic_migration.EXECUTION_V3, "repair", "replacement-v1")
        task, _ = run(env)
    assert task["error_code"] == "MIGRATION_MODEL_HTTP_ERROR"
    return task


@pytest.mark.parametrize(
    "change",
    [
        "quarantine",
        "model_policy",
        "endpoint",
        "escalation",
        "execution",
        "unchanged",
        "replacement",
        "legacy_resume",
    ],
)
def test_failed_semantic_retry_uses_compatible_plan_once(env, monkeypatch, change):
    client, settings, _ = env
    task = failed_semantic_task(env, monkeypatch, replacement=change == "replacement")
    tid = task["task_id"]
    receipts = (
        select(ZoneAMigrationCall.__table__)
        .filter_by(task_id=tid)
        .order_by(ZoneAMigrationCall.call_id)
    )
    with Session(client.app.state.engine) as db:
        digest = db.get(ZoneAMigrationTask, tid).batch_plan_sha256
        before = db.execute(receipts).all()
        assert digest and {r.state for r in before} == {"succeeded", "failed"}

    if change == "quarantine":
        settings.zone_a_partial_quarantine_enabled = True
    elif change == "model_policy":
        settings.zone_a_disable_thinking_models = {MODELS[1]}
    elif change == "endpoint":
        settings.approved_litellm_base_urls = "https://new.example.test/v1"
        with Session(client.app.state.engine) as db, db.begin():
            config = db.get(PlatformModelConfig, "default")
            config.base_url = settings.approved_litellm_base_urls
            config.version += 1
    elif change == "escalation":
        settings.llm_escalation_model = "escalation"
        settings.platform_model_budgets["escalation"] = BUDGET
        settings.llm_escalation_protocol = "openai_chat"
        settings.llm_escalation_stage1_task_cap = 1
    elif change == "legacy_resume":
        settings.stage1_verification_protocol = "legacy"
    elif change == "execution":
        with Session(client.app.state.engine) as db, db.begin():
            batch = db.get(ZoneAMigrationTask, tid).batches[0]
            anchor = json.loads(batch.anchor_json)
            anchor["_execution"]["repair"] = "obsolete"
            batch.anchor_json = json.dumps(anchor)
    retry = client.post(f"{ZONE}/migration-tasks/{tid}/retry").json()["data"]
    fresh = change in {"quarantine", "model_policy", "execution", "endpoint", "escalation"}
    assert (retry["task_id"] != tid) == fresh
    assert retry["attempt_count"] == task["attempt_count"] + 1
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        assert old.stale_ignored == fresh and old.batch_plan_sha256 == digest
        assert db.execute(receipts).all() == before
        assert set(db.scalars(select(ZoneAMigrationTask.task_id))) == {tid, retry["task_id"]}

    done = client.post(f"{ZONE}/migration-tasks/{retry['task_id']}/run").json()["data"]
    assert done["stage"] == "staged_candidate", done
    with Session(client.app.state.engine) as db:
        current = db.get(ZoneAMigrationTask, retry["task_id"])
        assert (current.batch_plan_sha256 != digest) == (fresh and change != "execution")
        execution = json.loads(current.batches[0].anchor_json)["_execution"]
        assert execution.get("partial_quarantine_enabled", False) == (change == "quarantine")


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize(
    "state",
    [
        "is_frozen",
        "is_deprecated",
        "latest_task_id",
        "latest_version_id",
        "published_version_id",
        "snapshot_sha256",
    ],
)
def test_retry_requires_current_writable_unpublished_version(env, monkeypatch, state, changed):
    client, settings, _ = env
    task = failed_semantic_task(env, monkeypatch)
    tid = task["task_id"]
    settings.zone_a_partial_quarantine_enabled = changed
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        doc = db.get(ZoneADocument, row.doc_id)
        if state == "snapshot_sha256":
            db.get(ZoneADocumentVersion, row.version_id).snapshot_sha256 = "a" * 64
        elif state == "published_version_id":
            doc.published_version_id = row.version_id
        else:
            setattr(doc, state, True if state.startswith("is_") else "superseded")
    response = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert response.status_code == 409 and response.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationTask)).one()
        assert not row.stale_ignored and row.attempt_count == task["attempt_count"]


def test_changed_semantic_retry_requires_semantic_deployment(env, monkeypatch):
    client, settings, _ = env
    tid = failed_semantic_task(env, monkeypatch)["task_id"]
    settings.zone_a_partial_quarantine_enabled = True
    settings.stage1_verification_protocol = "legacy"
    response = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert response.status_code == 409 and response.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        row = db.scalars(select(ZoneAMigrationTask)).one()
        assert row.task_id == tid and not row.stale_ignored and row.status == "failed"


def test_pending_orphan_requires_reconciliation_before_repair(env):
    client, _, gateway = env
    gateway.mode = "timeout"
    task, _ = run(env)
    tid, cid = task["task_id"], task["outstanding_call_id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.status, row.stage, row.job_id = "pending", "queued", None
        row.attempt_count += 1
    url = f"{ZONE}/migration-tasks/{tid}/retry"
    blocked = client.post(url)
    assert blocked.status_code == 409 and blocked.json()["code"] == "MODEL_RESULT_UNKNOWN"
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        assert row.job_id is None and row.outstanding_call_id == cid
    assert client.post(url, params=dict(reconciled_call_id=cid)).status_code == 200
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        assert row.job_id and row.outstanding_call_id is None


@pytest.mark.parametrize("mutation", ["policy", "attempt", "anchor"])
def test_retry_revalidates_after_unlocked_planning(env, monkeypatch, mutation):
    from sqlalchemy import event

    from semantica_agent.modules.documents import semantic_migration

    client, _, _ = env
    tid = failed_semantic_task(env, monkeypatch)["task_id"]
    prepare = semantic_migration.prepare_task_plan
    engine = client.app.state.engine
    active = set()

    @event.listens_for(engine, "checkout")
    def checkout(connection, *_):
        assert not active
        active.add(connection)

    @event.listens_for(engine, "checkin")
    def checkin(connection, *_):
        active.discard(connection)

    def concurrent_change(*args, **kwargs):
        assert not active
        result = prepare(*args, **kwargs)
        with Session(engine) as db, db.begin():
            if mutation == "policy":
                db.get(PlatformModelConfig, "default").version += 1
            elif mutation == "attempt":
                db.get(ZoneAMigrationTask, tid).attempt_count += 1
            else:
                db.get(ZoneAMigrationTask, tid).batches[0].anchor_json = "{}"
        return result

    monkeypatch.setattr(semantic_migration, "prepare_task_plan", concurrent_change)
    response = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert response.status_code == 409
    with Session(engine) as db:
        row = db.scalars(select(ZoneAMigrationTask)).one()
        assert row.status == "failed" and not row.stale_ignored


@pytest.mark.skipif(
    not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL tools"
)
def test_concurrent_retries_commit_one_replacement(pg, monkeypatch):
    from semantica_agent.modules.documents import semantic_migration

    environment = semantic_environment(pg[0])
    client, settings, _ = environment
    tid = failed_semantic_task(environment, monkeypatch)["task_id"]
    settings.zone_a_partial_quarantine_enabled = True
    prepared = Barrier(2, timeout=15)
    prepare = semantic_migration.prepare_task_plan

    def overlap(*args, **kwargs):
        result = prepare(*args, **kwargs)
        prepared.wait()
        return result

    monkeypatch.setattr(semantic_migration, "prepare_task_plan", overlap)
    url = f"{ZONE}/migration-tasks/{tid}/retry"
    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(client.post, [url, url]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        fresh = db.scalars(select(ZoneAMigrationTask).filter_by(status="pending")).one()
        assert old.stale_ignored and fresh.attempt_count == old.attempt_count + 1
        assert db.get(ZoneADocument, old.doc_id).latest_task_id == fresh.task_id


@pytest.mark.parametrize(
    "protocol", ["stage1-semantic-v2", "stage1-semantic-v3", "invalid", "unmarked"]
)
def test_failed_generation_preserves_historical_plan(env, monkeypatch, protocol):
    client, settings, _ = _legacy_gateway(env)
    url = upload(client, "Sales are recorded.")
    tid = _stop_before_first_call(monkeypatch, client, url + "/run", "invoke")["task_id"]
    settings.stage1_verification_protocol = "semantic_v2"
    with Session(client.app.state.engine) as db, db.begin():
        task = db.get(ZoneAMigrationTask, tid)
        digest = task.batch_plan_sha256
        assert digest and not db.scalar(select(ZoneAMigrationCall))
        task.status, task.failure_stage = "failed", "generate"
        task.error_code = "INVALID_MENTION"
        batch = task.batches[0]
        batch.stage = "generate_failed"
        anchor = json.loads(batch.anchor_json)
        if protocol != "unmarked":
            anchor["_execution"] = {"protocol": protocol}
        batch.anchor_json = saved = json.dumps(anchor)
    response = client.post(url + "/retry")
    assert response.status_code == 200 and response.json()["data"]["task_id"] != tid
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        assert old.stale_ignored and old.batch_plan_sha256 == digest
        assert old.batches[0].anchor_json == saved and old.batches[0].stage == "generate_failed"


def test_legacy_invalid_mention_replans_without_erasing_checkpoint(env, monkeypatch):
    client, settings, gateway = _legacy_gateway(env)

    def invalid(**kwargs):
        raise DualModelCallError(stage="generate", code="INVALID_MENTION", message="invalid")

    monkeypatch.setattr(gateway, "generate_structured_candidates", invalid)
    task, _ = run(env)
    assert task["error_code"] == "INVALID_MENTION"
    tid = task["task_id"]
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        digest = old.batch_plan_sha256
        anchor = old.batches[0].anchor_json
        calls = db.execute(select(ZoneAMigrationCall.__table__)).all()
        assert calls and digest
    settings.stage1_verification_protocol = "semantic_v2"
    response = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert response.status_code == 200 and response.json()["data"]["task_id"] != tid
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        assert old.stale_ignored and old.batch_plan_sha256 == digest
        assert old.batches[0].anchor_json == anchor and old.batches[0].stage == "generate_failed"
        assert db.execute(select(ZoneAMigrationCall.__table__)).all() == calls


def test_unchanged_replacement_budget_cannot_restart(env, monkeypatch):
    client, _, _ = env
    tid = failed_semantic_task(env, monkeypatch, replacement=True)["task_id"]
    with Session(client.app.state.engine) as db, db.begin():
        db.get(ZoneAMigrationTask, tid).error_code = "MIGRATION_BUDGET_EXHAUSTED"
    response = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert response.status_code == 409 and response.json()["code"] == "TASK_NOT_RETRYABLE"


@pytest.mark.parametrize("interrupted", [False, True])
def test_changed_plan_requires_reconciliation_before_fresh_retry(env, interrupted):
    client, settings, gateway = env
    gateway.mode = "timeout"
    task, _ = run(env)
    tid = task["task_id"]
    call_id = task["outstanding_call_id"]
    assert call_id
    if interrupted:
        with Session(client.app.state.engine) as db, db.begin():
            row = db.get(ZoneAMigrationTask, tid)
            row.status, row.stage, row.error_code = "migrating", "generating", None
            row.updated_at -= timedelta(days=1)
            db.get(ZoneAMigrationCall, call_id).state = "sent"
    settings.zone_a_partial_quarantine_enabled = True
    url = f"{ZONE}/migration-tasks/{tid}/retry"
    blocked = client.post(url)
    assert blocked.status_code == 409 and blocked.json()["code"] == "MODEL_RESULT_UNKNOWN"
    with Session(client.app.state.engine) as db:
        old = db.get(ZoneAMigrationTask, tid)
        assert old.outstanding_call_id == call_id and not old.stale_ignored
        assert list(db.scalars(select(ZoneAMigrationTask.task_id))) == [tid]
    retry = client.post(url, params=dict(reconciled_call_id=call_id)).json()["data"]
    assert retry["task_id"] != tid


def test_semantic_window_replan_preserves_receipts(env):
    client, settings, g = env
    settings.platform_model_budgets[MODELS[1]] = BUDGET.model_copy(
        update=dict(audit_target_input=5800)
    )
    g.changes = dict(summary_claim="x" * 1800)
    task, _ = run(env)
    assert task["error_code"] == "MODEL_WINDOW_EXCEEDED" and task["failure_stage"] == "audit"
    url = ZONE + "/migration-tasks/" + task["task_id"]
    with Session(client.app.state.engine) as db, db.begin():
        old = db.get(ZoneAMigrationTask, task["task_id"])
        old.outstanding_call_id = unknown = token_hex(16)
    assert client.post(url + "/retry").status_code == 409
    assert client.post(url + "/retry", params=dict(reconciled_call_id=unknown)).status_code == 409
    with Session(client.app.state.engine) as db, db.begin():
        db.get(ZoneAMigrationTask, task["task_id"]).outstanding_call_id = None
    settings.platform_model_budgets[MODELS[1]] = BUDGET
    fresh = client.post(url + "/retry").json()["data"]
    assert (
        fresh["task_id"] != task["task_id"] and fresh["attempt_count"] == task["attempt_count"] + 1
    )
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, task["task_id"]).stale_ignored
        assert db.get(ZoneAMigrationTask, fresh["task_id"]).batch_plan_sha256 is None
        assert db.scalar(
            select(ZoneAMigrationCall).filter_by(task_id=task["task_id"], state="succeeded")
        )
    assert (
        client.post(ZONE + "/migration-tasks/" + fresh["task_id"] + "/run").json()["data"]["stage"]
        == "staged_candidate"
    )


def test_final_edge_guards(monkeypatch, env):
    from semantica_agent.modules.documents.semantic_extraction import (
        _matches,
        _operand_drift,
        disclosed,
    )

    assert not _matches("x = 10", "x = 10e3")
    assert _operand_drift("a - b", "(b) - (a)")
    assert disclosed("Check primary  key uniqueness", set())

    class ShortResp:
        headers = {"Content-Length": "500 "}

        def read(self, _n=-1):
            return b'{"choices":[]}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: ShortResp())
    with pytest.raises(DualModelCallError) as exc:
        HttpPlatformDualModelClient().call_semantic_stage(
            stage="audit",
            base_url="https://gateway.example",
            api_key=token_hex(),
            call_id="c1",
            model=MODELS[1],
            budget=BUDGET,
            system_prompt="audit",
            payload={},
            audit=True,
        )
    assert exc.value.code == "MIGRATION_MODEL_UNREACHABLE"

    client, settings, _ = env
    url = upload(client, "revenue = price - cost")
    tid = url.split("/")[-1]
    from semantica_agent.modules.documents import usecases as doc_usecases

    def concurrent_finish(*args, **kwargs):
        with Session(client.app.state.engine) as db, db.begin():
            t = db.get(ZoneAMigrationTask, tid)
            t.status = t.stage = "verify_warning"
        from semantica_agent.core.errors import AppError

        raise AppError(status_code=412, code="MODEL_WINDOW_UNKNOWN", message="late")

    monkeypatch.setattr(doc_usecases, "resolve_model_policy", concurrent_finish)
    res = client.post(url + "/run")
    assert res.status_code == 200 and res.json()["data"]["stage"] == "verify_warning"
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, tid).stage == "verify_warning"


@pytest.mark.parametrize("code", ["MIGRATION_MODEL_OUTPUT_LIMIT", "BATCH_PLAN_CHANGED"])
def test_semantic_replan_on_output_limit_and_plan_changed(env, code):
    client, _, g = env
    g.mode = "bad_quote"
    task, _ = run(env)
    tid = task["task_id"]
    url = ZONE + "/migration-tasks/" + tid
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.error_code = code
        row.outstanding_call_id = unknown = token_hex(16)
    assert client.post(url + "/retry").status_code == 409
    assert client.post(url + "/retry", params=dict(reconciled_call_id=unknown)).status_code == 409
    with Session(client.app.state.engine) as db, db.begin():
        db.get(ZoneAMigrationTask, tid).outstanding_call_id = None
    fresh = client.post(url + "/retry").json()["data"]
    assert fresh["task_id"] != tid and fresh["attempt_count"] == task["attempt_count"] + 1
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, tid).stale_ignored
        assert db.get(ZoneAMigrationTask, fresh["task_id"]).batch_plan_sha256 is None
    g.mode = ""
    done = client.post(ZONE + "/migration-tasks/" + fresh["task_id"] + "/run").json()["data"]
    assert done["stage"] == "staged_candidate"


@pytest.mark.parametrize("generate_failed", [False, True])
def test_legacy_output_limit_does_not_replan_to_semantic(env, generate_failed):
    client, settings, gateway, task = _legacy_verify_failure(env)
    tid = task["task_id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.error_code = "MIGRATION_MODEL_OUTPUT_LIMIT"
        row.outstanding_call_id = None
        if generate_failed:
            row.failure_stage = "generate"
            row.completed_stages_json = "[]"
            row.batches[0].stage = "generate_failed"
            row.batches[0].generated_json = None
    settings.stage1_verification_protocol = "semantic_v2"
    gateway.fail_verify = False
    url = ZONE + "/migration-tasks/" + tid
    retried = client.post(url + "/retry").json()["data"]
    assert retried["task_id"] == tid
    done = client.post(url + "/run").json()["data"]
    assert done["stage"] == "staged_candidate" and len(gateway.verify_calls) == 2


@pytest.mark.parametrize("bad_json", ["{malformed", "[[]]", "[" * 10000 + "]" * 10000])
def test_corrupted_completed_stages_refuses_destructive_legacy_reset(env, bad_json):
    client, _, _, task = _legacy_verify_failure(env)
    tid = task["task_id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.error_code = "MIGRATION_MODEL_OUTPUT_LIMIT"
        row.failure_stage = "generate"
        row.completed_stages_json = bad_json
        row.outstanding_call_id = None
        row.batches[0].stage = "generate_failed"
        row.batches[0].generated_json = None
        original_digest = row.batch_plan_sha256
    res = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert res.status_code == 409 and res.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        assert row.batch_plan_sha256 == original_digest
        assert row.completed_stages_json == bad_json
        assert len(row.batches) == 1


def test_corrupted_completed_stages_blocks_legacy_window_replacement(env):
    client, settings, _, task = _legacy_verify_failure(env)
    settings.stage1_verification_protocol = "legacy"
    tid = task["task_id"]
    deep_json = "[" * 10000 + "]" * 10000
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        row.error_code = "MODEL_WINDOW_EXCEEDED"
        row.failure_stage = "verify"
        row.completed_stages_json = deep_json
        row.outstanding_call_id = None
        original_digest = row.batch_plan_sha256
    res = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert res.status_code == 409 and res.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        assert row.batch_plan_sha256 == original_digest
        assert row.completed_stages_json == deep_json


def test_corrupted_completed_stages_blocks_pending_orphan_repair(env):
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, _, _ = env
    url = upload(client, "revenue = price - cost")
    tid = url.split("/")[-1]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ZoneAMigrationTask, tid)
        if row.job_id:
            job = db.get(BackgroundJob, row.job_id)
            if job is not None:
                db.delete(job)
            row.job_id = None
        row.completed_stages_json = "{malformed"
    res = client.post(f"{url}/retry")
    assert res.status_code == 409 and res.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        row = db.get(ZoneAMigrationTask, tid)
        assert row.job_id is None
        assert row.completed_stages_json == "{malformed"


def test_concurrent_policy_change_to_unbudgeted_model_returns_409(env, monkeypatch):
    from semantica_agent.modules.documents import usecases as doc_usecases
    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, _, g = env
    g.mode = "bad_quote"
    task, _ = run(env)
    tid = task["task_id"]
    real_resolve = doc_usecases.resolve_model_policy

    def race_resolve(*args, **kwargs):
        with Session(client.app.state.engine) as db, db.begin():
            cfg = db.get(PlatformModelConfig, "default")
            cfg.default_distill_model = "unbudgeted-model"
            cfg.version += 1
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(doc_usecases, "resolve_model_policy", race_resolve)
    res = client.post(f"{ZONE}/migration-tasks/{tid}/retry")
    assert res.status_code == 409
    assert res.json()["code"] == "TASK_NOT_RETRYABLE"


def test_exhausted_replacement_task_cannot_supersede_when_no_plan_fits(env, monkeypatch):
    from semantica_agent.modules.documents import semantic_migration as sm

    client, settings, _ = env
    settings.stage1_max_reserved_input_tokens = 1024
    settings.zone_a_partial_quarantine_enabled = False
    with monkeypatch.context() as sub:
        sub.setitem(sm.EXECUTION_V3, "repair", "replacement-v1")
        task, _ = run(env)
    assert task["error_code"] == "MIGRATION_BUDGET_EXHAUSTED"
    tid = task["task_id"]
    url = f"{ZONE}/migration-tasks/{tid}/retry"
    assert client.post(url).status_code == 409
    settings.platform_model_budgets[MODELS[0]] = BUDGET.model_copy(update=dict(window=8501))
    assert client.post(url).status_code == 409
    with Session(client.app.state.engine) as db:
        assert not db.get(ZoneAMigrationTask, tid).stale_ignored
