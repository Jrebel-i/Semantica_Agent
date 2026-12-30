"""Human review of blocked migrations before the first draft exists."""

import json

import pytest
from native_adp_helpers import REVIEW, build_release, commit_adp, data
from native_adp_helpers import prepare as prepare_warehouse
from sqlalchemy import select
from test_build_incremental import URL, execute
from test_cross_doc_migration import MapClient, migrate, upload
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_semantic_pipeline import Local, prepare
from test_snapshot_approval import QUEUE, approve
from test_synthesis_control import command, post
from test_synthesis_router import ROOT
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.distillation.synthesis_review import (
    pending_migration_review,
    proposal_outcomes,
    set_run_blocker,
)
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter, resolve_project_git_repo


def blocked(kb, kind, code, reason):
    engine, settings, run = prepare(kb)
    with create_session_factory(engine).begin() as db:
        live = db.get(Run, run.run_id)
        set_run_blocker(live, kind=kind, code=code, message=reason, details={"count": 1})
    return engine, settings, run


@pytest.mark.parametrize("reject", ["audit", "reduce"])
def test_supplement_reaudits_identical_candidates(kb, reject):
    from test_distillation_auto_approval import setup
    from test_stage2_semantic_v2 import Gateway, _reject_formula_drift
    from test_synthesis_checkpoints import dispatch

    class ReviewGateway(Gateway):
        rejecting = True

        def respond(self, **kwargs):
            response = super().respond(**kwargs)
            if self.rejecting and reject == "audit":
                for vote in response.get("verdicts", []):
                    _reject_formula_drift(vote)
            return response

    client, settings = kb
    engine, _, run = setup(kb, 2)
    settings.distillation_require_manual_approval = False
    gateway = ReviewGateway("CONTRADICTORY" if reject == "reduce" else "COMPLEMENTARY")
    first = analyze(
        engine, settings, run.run_id, client=gateway, job=dispatch(client, run, "before-review")
    )
    assert first.phase == "blocked", first.blocker
    reason = "SUPPLEMENT-UNCHANGED-421"
    queued = data(
        post(
            client,
            run,
            "review",
            dict(command(first.version), decision="supplement", reason=reason),
        )
    )
    gateway.rejecting = False
    gateway.relation = "COMPLEMENTARY"
    before = len(gateway.calls)
    done = analyze(
        engine, settings, run.run_id, client=gateway, job=claim_job(engine, queued["job_id"])
    )
    retried = gateway.calls[before:]
    assert {m for m, kind, _ in retried if kind == "AuditWireV3"} == {"qwen-max", "second"}
    assert {m for m, kind, _ in retried if kind == "ReduceRelationResponse"} == {
        "qwen-plus",
        "qwen-max",
        "second",
    }
    assert all(
        "review_hint" not in p and reason not in str(p)
        for _, kind, p in gateway.calls
        if kind == "InventoryWireV3"
    )
    assert done.phase == "merged", done.blocker
    draft = data(client.get(f"{QUEUE}/items/{done.proposal_id}"))
    assert draft["status"] == "pending_review" and not draft["commit_job_id"]


def test_semantic_supplement_keeps_both_inventory_requests_blind(kb):
    from test_distillation_auto_approval import setup
    from test_stage2_semantic_v2 import Gateway

    from semantica_agent.modules.distillation.synthesis_review import requires_migration_review

    client, settings = kb
    engine, _, run = setup(kb)
    settings.distillation_require_manual_approval = False
    with create_session_factory(engine).begin() as db:
        set_run_blocker(
            db.get(Run, run.run_id), kind="evidence", code="EVIDENCE_MISSING", message="待补证"
        )
    reason = "SUPPLEMENT-ONLY-8237"
    queued = data(
        post(client, run, "review", dict(command(), decision="supplement", reason=reason))
    )

    class InspectGateway(Gateway):
        def respond(self, **kwargs):
            body = kwargs["request"].decode()
            if "InventoryWireV3" in body:
                assert reason not in body and "review_hint" not in body
            return super().respond(**kwargs)

    gateway = InspectGateway()
    done = analyze(
        engine, settings, run.run_id, client=gateway, job=claim_job(engine, queued["job_id"])
    )
    assert {m for m, kind, _ in gateway.calls if kind == "InventoryWireV3"} == {
        "qwen-max",
        "second",
    }
    assert [p["review_hint"] for _, kind, p in gateway.calls if kind == "Stage2ExtractWireV3"] == [
        reason
    ]
    assert done.phase == "merged" and done.proposal_id
    with create_session_factory(engine)() as db:
        assert requires_migration_review(db, run.project_id, done.proposal_id)
    draft = data(client.get(f"{QUEUE}/items/{done.proposal_id}"))
    assert draft["status"] == "pending_review" and not draft["commit_job_id"]


def test_keep_existing_closes_only_business_item_with_versioned_reason(kb):
    client, _ = kb
    engine, settings, run = blocked(kb, "conflict", "GRAIN_CONFLICT", "退款归属日待确认")
    url = ROOT + run.run_id
    detail = client.get(url).json()["data"]
    assert detail.get("review_kind") == "conflict"
    assert detail["blocker_details"] == {"count": 1}
    assert detail["available_actions"] == ["supplement", "keep", "reanalyze"]
    for action in ("resume", "cancel"):
        assert post(client, run, action).status_code == 409
    body = dict(command(), decision="keep", reason="财务尚未确认退款日，沿用支付日")
    outsider = _seed_user_headers(settings, user_id="outsider", username="peer", role_id="user")
    assert post(client, run, "review", body, headers=outsider).status_code == 403
    assert post(client, run, "review", dict(body, reason=" ")).status_code >= 400
    assert post(client, run, "review", dict(body, expected_version=2)).status_code == 409
    result = post(client, run, "review", body)
    assert result.status_code == 200, result.text
    assert post(client, run, "review", body).json()["data"] == result.json()["data"]
    assert post(client, run, "review", dict(body, reason="其他理由")).status_code == 409
    current = client.get(url).json()["data"]
    assert current["review_kind"] is None and current["phase"] == "kept"
    assert current["review_history"][0]["reason"] == body["reason"]
    assert all(
        current[k] is None for k in ("blocker", "blocker_code", "blocker_kind", "blocker_details")
    )
    assert current["version"] == 2 and current["proposal_id"] is None
    assert post(client, run, body=command(2, "restart")).status_code == 409
    with create_session_factory(engine)() as db:
        assert db.scalar(select(DistillationProposal)) is None


def test_supplement_is_checked_against_original_sources_and_never_auto_approved(kb):
    client, _ = kb

    class UnverifiedScope(Local):
        def complete(self, **kwargs):
            answer = super().complete(**kwargs)
            if kwargs["model"] == "qwen-max":
                answer["core_definitions"][0]["rule"]["object"] = "有效订单"
            return answer

    engine, settings, run = prepare(kb)
    settings.distillation_require_manual_approval = False
    first = analyze(engine, settings, run.run_id, client=UnverifiedScope())
    detail = data(client.get(ROOT + run.run_id))
    assert detail["review_kind"] == "evidence" and detail["blocker_code"] == "EVIDENCE_MISSING"
    body = dict(command(first.version), decision="supplement", reason="仅限已出票且非测试订单")
    result = post(client, run, "review", body)
    assert result.status_code == 200, result.text
    queued = data(result)
    assert queued["synthesis_run_id"] == run.run_id and queued["phase"] == "queued"
    model = Local()
    live = analyze(
        engine, settings, run.run_id, client=model, job=claim_job(engine, queued["job_id"])
    )
    assert model.requests[0][1]["review_hint"] == body["reason"]
    assert "review_hint" not in model.requests[1][1]
    assert live.proposal_id
    path = f"{QUEUE}/items/{live.proposal_id}"
    draft = data(client.get(path))
    assert draft["status"] == "pending_review" and not draft["commit_job_id"]
    approved = data(approve(client, draft))
    assert approved["status"] == "approved"
    execute(client, approved["commit_job_id"])
    committed = data(client.get(path))
    repo = ZoneCGitAdapter(
        resolve_project_git_repo(
            "proj_kb",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )
    )
    assert repo.get_head_sha() == committed["committed_sha"]
    (file,) = draft["files"]
    assert "有效订单" in repo.get_file_content_at_head(file["file_path"])
    drain(engine, settings)
    execute(client, committed["build_job_id"])
    current = data(client.get(URL))["current"]
    assert current["c_commit"] == committed["committed_sha"]
    assert current["release_id"] != run.frozen["release_id"]
    published = read_release(engine, settings, "proj_kb", user_id=run.user_id).manifest
    ref = draft["evidence_items"][0]["target_ref"]
    (rule,) = [n for n in published["graph"] if n["zone"] == "C" and n["id"] == ref]
    assert rule["file_path"] == file["file_path"]
    detail = data(client.get(ROOT + run.run_id))
    assert detail["outcome"] == "published" and detail["baseline_stale"]
    assert detail["review_history"][0]["reason"] == body["reason"]
    with create_session_factory(engine)() as db:
        db.get(CurrentRelease, "proj_kb").release_id = run.frozen["release_id"]
        db.flush()
        assert proposal_outcomes(db, "proj_kb", [live.proposal_id]) == {
            live.proposal_id: "committed"
        }
        db.get(DistillationProposal, live.proposal_id).commit_status = "needs_reconcile"
        db.flush()
        assert proposal_outcomes(db, "proj_kb", [live.proposal_id]) == {
            live.proposal_id: "commit_failed"
        }


@pytest.mark.parametrize("kind", ["technical", "budget"])
def test_technical_block_is_not_a_business_decision(kb, kind):
    client, _ = kb
    _, _, run = blocked(kb, kind, "LIMIT", "证据不足以完成自动核验")
    body = dict(command(), decision="keep", reason="保留现状")
    assert post(client, run, "review", body).status_code == 409
    detail = data(client.get(ROOT + run.run_id))
    assert detail["review_kind"] is None
    assert detail["available_actions"] == ["resume", "reanalyze", "cancel"]


def test_confirmed_contradiction_requires_new_extraction_and_keeps_unresolved_review(kb):
    from test_stage2_semantic_v2 import Gateway, setup

    from semantica_agent.modules.distillation.evidence_ledger import Decision

    client, _ = kb
    engine, settings, run = setup(kb, 2, tails=["含税", "不含税"])
    first = analyze(engine, settings, run.run_id, client=Gateway("CONTRADICTORY"))
    assert first.phase == "blocked"
    body = dict(
        command(first.version), decision="supplement", reason="请核实含税与不含税的适用范围"
    )
    result = post(client, run, "review", body)
    assert result.status_code == 200, result.text
    model = Gateway("CONTRADICTORY")
    job = claim_job(engine, result.json()["data"]["job_id"])
    retried = analyze(engine, settings, run.run_id, client=model, job=job)
    assert model.calls[0][1] == "Stage2ExtractWireV3"
    assert model.calls[0][2]["review_hint"] == body["reason"]
    assert retried.phase == "blocked" and not retried.proposal_id
    current = client.get(ROOT + run.run_id).json()["data"]
    assert current["review_kind"] == "conflict"
    assert current["review_history"][0]["reason"] == body["reason"]
    with create_session_factory(engine)() as db:
        original = db.scalars(
            select(Decision)
            .filter_by(run_id=run.run_id, status="CONFLICTED")
            .where(Decision.version <= first.version)
        ).all()
        assert len(original) >= 2 and all(row.rules for row in original)


def test_current_release_retains_unrelated_approval_until_replacement(warehouse, sources):
    client, _, factory, _ = warehouse
    pid = "proj_dw"
    prepare_warehouse(warehouse)
    before = build_release(client)

    def publish(name, description, operation="create"):
        result = commit_adp(
            client,
            [
                dict(
                    file_path=f"ontology/{name}.ontology.yaml",
                    operation=operation,
                    yaml_content=f"""version: 0.3.0.dev0
name: {name}
ontology:
- concept: Region
  type: ValueType
  description: {description}
  extends: [String]
  annotations:
    semantica: {{schema_version: 1, ref: 'concept:{name}__region', display_name: {description}}}
""",
                )
            ],
        )
        build_release(client)
        return result["proposal_id"]

    a = publish("shop", "门店区域")
    b = publish("sales", "销售区域")
    with factory() as db:
        assert proposal_outcomes(db, pid, [a, b]) == {a: "published", b: "published"}
        db.get(DistillationProposal, a).committed_revision += 1
        db.flush()
        assert proposal_outcomes(db, pid, [a]) == {a: "committed"}
    c = publish("shop", "门店所在区域", "update")
    with factory() as db:
        assert proposal_outcomes(db, pid, [a, b, c]) == {
            a: "committed",
            b: "published",
            c: "published",
        }
        db.get(CurrentRelease, pid).release_id = before
        db.flush()
        assert proposal_outcomes(db, pid, [a, b, c]) == dict.fromkeys([a, b, c], "committed")


def test_invalid_reducer_is_technical(kb):
    from test_stage2_semantic_v2 import Gateway, setup

    class MismatchedIds(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "relations" in result:
                result["relations"][0]["left_id"] = "unknown"
            return result

    engine, settings, run = setup(kb, 2, tails=["含税", "不含税"])
    result = analyze(engine, settings, run.run_id, client=MismatchedIds())
    assert result.blocker_kind == "technical"
    assert result.blocker_code == "REDUCER_PROTOCOL_FAILED"
    detail = data(kb[0].get(ROOT + run.run_id))
    assert detail["review_kind"] is None and "keep" not in detail["available_actions"]
    with create_session_factory(engine)() as db:
        assert db.scalar(select(Run).where(pending_migration_review())) is None


@pytest.mark.parametrize("phase", ["queued", "pausing"])
def test_stale_active_run_does_not_advertise_reanalysis(phase):
    from semantica_agent.modules.distillation.synthesis_control import actions

    assert actions(phase, baseline_stale=True) == []


@pytest.mark.parametrize("flag", ["is_deprecated", "is_frozen"])
def test_new_document_allows_stale_metadata_until_revocation(kb, flag):
    from test_document_snapshots import ZONE, confirm, stage

    client, settings = kb
    _, _, run = blocked(kb, "evidence", "EVIDENCE_MISSING", "待补证")
    url = ROOT + run.run_id
    task = stage(client, "其他业务规则", filename="another.md")
    confirm(client, settings, task)
    detail = data(client.get(url))
    assert detail["baseline_stale"] and detail["available_actions"] == ["reanalyze"]
    assert client.get(url + "/evidence").status_code == 409
    data(client.patch(f"{ZONE}/documents/{task['doc_id']}/flags", json={flag: True}))
    assert client.get(url).json()["code"] == "A_EVIDENCE_STALE"
    data(client.patch(f"{ZONE}/documents/{task['doc_id']}/flags", json={flag: False}))
    assert client.get(url).json()["code"] == "A_EVIDENCE_STALE"


def test_same_scope_reimport_allows_metadata_but_narrowing_revokes_it(warehouse, sources):
    from test_zone_b_publication import BASE, CONFIG

    client = warehouse[0]
    prepare_warehouse(warehouse)
    upload(client, "净销售", [("Net Sales", "definition", "Net Sales为订单成交金额-退款金额。")])
    build_release(client)
    (run,) = migrate(client, "scope")
    url = f"{REVIEW}/synthesis-runs/{run['synthesis_run_id']}"
    prepare_warehouse(warehouse, "DECIMAL(18,2)")
    response = client.get(url)
    assert response.status_code == 200 and data(response)["baseline_stale"]
    data(
        client.put(
            BASE + "/config",
            json=dict(
                CONFIG,
                catalog_whitelist=["hive.air_dw"],
                confirm_scope_change=True,
            ),
        )
    )
    assert prepare_warehouse(warehouse)["scope_changed"]
    denied = client.get(url)
    assert denied.status_code == 409 and denied.json()["code"] == "A_EVIDENCE_STALE"
    assert "Net Sales" not in denied.text and "blocker_details" not in denied.text
    data(client.put(BASE + "/config", json=dict(CONFIG, confirm_scope_change=True)))
    assert prepare_warehouse(warehouse)["scope_changed"]
    assert client.get(url).json()["code"] == "A_EVIDENCE_STALE"


class BatchModel(MapClient):
    def complete(self, **kwargs):
        payload = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        if payload["target"] == "手续费":
            raise TimeoutError
        return super().complete(**kwargs)


def test_four_targets_and_stale_sibling_reanalysis(warehouse, sources):
    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    client.app.state.settings.distillation_require_manual_approval = False
    upload(client, "成交", [("GMV", "definition", "GMV指订单成交金额。")])
    upload(client, "净销售", [("Net Sales", "definition", "Net Sales为订单成交金额-退款金额。")])
    upload(client, "字典", [("订单金额", "definition", "订单金额按含税计算。")])
    upload(client, "政策", [("订单金额", "definition", "订单金额按净额计算。")])
    upload(client, "费用", [("手续费", "definition", "手续费指出票费用。")])
    build_release(client)
    runs = {r["target"]: r for r in migrate(client, "mixed", model=BatchModel())}
    assert len(runs) == 4, runs
    clean, missing = runs["GMV"], runs["Net Sales"]
    assert missing["blocker_code"] == "BUSINESS_RULE_UNSUPPORTED", missing
    assert missing["review_kind"] == "evidence" and not missing["proposal_id"]
    assert runs["订单金额"]["review_kind"] == "conflict"
    assert runs["手续费"]["blocker_kind"] == "technical"
    assert runs["手续费"]["available_actions"] == ["resume", "reanalyze", "cancel"]
    with factory() as db:
        assert set(db.scalars(select(Run.target).where(pending_migration_review()))) == {
            "Net Sales",
            "订单金额",
        }
    path = f"{REVIEW}/items/{clean['proposal_id']}"
    # BatchModel replays the old protocol. Without two independent audit
    # receipts the valid target must remain reviewable before its baseline moves.
    from test_native_knowledge_topics import decide

    pending = data(client.get(path))
    assert pending["status"] == "pending_review" and not pending["commit_job_id"]
    approved = data(decide(client, pending))
    assert approved["status"] == "approved"
    execute(client, approved["commit_job_id"])
    head = data(client.get(path))["committed_sha"]
    url = f"{REVIEW}/synthesis-runs/{missing['synthesis_run_id']}"
    stale = data(client.get(url))
    assert stale["baseline_stale"] and stale["available_actions"] == ["reanalyze"]
    assert stale["blocker_code"] == missing["blocker_code"] and stale["review_history"] == []
    assert client.get(url + "/evidence").json()["code"] == "A_EVIDENCE_STALE"
    body = command(stale["version"])
    for decision in ("keep", "supplement"):
        result = client.post(url + "/review", json=dict(body, decision=decision, reason="待核实"))
        assert result.status_code == 409 and result.json()["code"] == "A_EVIDENCE_STALE"
    child = data(client.post(url + "/reanalyze", json=body))
    assert child["previous_id"] == missing["synthesis_run_id"]
    assert data(client.get(url))["phase"] == "superseded"
    with factory() as db:
        new = db.get(Run, child["synthesis_run_id"])
        assert new.frozen["base_c_commit"] == head and new.phase == "queued"
    child_url = f"{REVIEW}/synthesis-runs/{child['synthesis_run_id']}"
    assert not data(client.get(child_url))["baseline_stale"]
    assert data(client.get(child_url + "/evidence"))["items"]
