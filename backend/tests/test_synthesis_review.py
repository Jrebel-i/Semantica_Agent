"""Human review of blocked migrations before the first draft exists."""

from sqlalchemy import select
from test_document_snapshots import kb as kb
from test_semantic_pipeline import Local, prepare
from test_synthesis_control import command, post
from test_synthesis_router import ROOT
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.jobs.usecases import claim_job


def blocked(kb, reason):
    engine, settings, run = prepare(kb)
    with create_session_factory(engine).begin() as db:
        live = db.get(Run, run.run_id)
        live.phase, live.blocker = "blocked", reason
    return engine, settings, run


def test_keep_existing_closes_only_business_item_with_versioned_reason(kb):
    client, _ = kb
    engine, settings, run = blocked(kb, "业务分歧 · 退款归属日待确认")
    url = ROOT + run.run_id
    detail = client.get(url).json()["data"]
    assert detail.get("review_kind") == "conflict"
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
    assert current["version"] == 2 and current["proposal_id"] is None
    assert post(client, run, body=command(2, "restart")).status_code == 409
    with create_session_factory(engine)() as db:
        assert db.scalar(select(DistillationProposal)) is None


def test_supplement_is_checked_against_original_sources_and_never_auto_approved(kb):
    client, _ = kb
    engine, settings, run = blocked(kb, "仍有来源或规则待核实")
    settings = settings.model_copy(update={"distillation_require_manual_approval": False})
    assert client.get(ROOT + run.run_id).json()["data"].get("review_kind") == "evidence"
    body = dict(command(), decision="supplement", reason="仅限已出票且非测试订单")
    result = post(client, run, "review", body)
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["synthesis_run_id"] == run.run_id and data["phase"] == "queued"
    model = Local()
    live = analyze(
        engine, settings, run.run_id, client=model, job=claim_job(engine, data["job_id"])
    )
    assert model.requests[0][1]["review_hint"] == body["reason"]
    assert "review_hint" not in model.requests[1][1]
    assert live.proposal_id
    with create_session_factory(engine)() as db:
        assert db.get(DistillationProposal, live.proposal_id).status == "pending_review"


def test_technical_block_is_not_a_business_decision(kb):
    client, _ = kb
    _, _, run = blocked(kb, "平台模型不可用或归并未完成")
    body = dict(command(), decision="keep", reason="保留现状")
    assert post(client, run, "review", body).status_code == 409
    assert client.get(ROOT + run.run_id).json()["data"]["review_kind"] is None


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
