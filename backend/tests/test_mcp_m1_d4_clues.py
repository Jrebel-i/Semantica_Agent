import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_build_incremental import execute, submit
from test_cli_clarifications import ROOT
from test_commit_group_s07_v2 import batch, decision, draft
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_feedback import GAP
from test_project_mcp import account, call, initialize

from semantica_agent.modules.distillation.evolution_models import (
    CliEvolutionClue,
    EvolutionRevisionSource,
    EvolutionSignal,
    ProjectEvolutionPolicy,
)
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.mcp import feedback_context, rate_limit, router
from semantica_agent.modules.mcp.models import McpSession


def test_schema_bytes():
    assert len(router.TOOLS) == 13
    raw = Path(router.__file__).with_name("tools.json").read_bytes()
    base = raw.split(b',\n  {\n    "name": "submit_knowledge_correction"')[0] + b"\n]\n"
    assert (
        hashlib.sha256(raw).hexdigest()
        == "f6eb71a449af5ab5e2a225467dae4914735efff85bf56b1ee0cb8143e37a907b"
    )
    assert (
        hashlib.sha256(base).hexdigest()
        == "8429522fc8053e37784ea331da3b24f57aba46a614fab78859d50643ec1e98ad"
    )


def test_projection_filters_rows_and_requires_unique_selection():
    target = "metric:shop__orders"
    result = dict(
        c_zone_hits=[{"entity_ref": target, "rows": [["secret"]]}],
        a_zone_chunks=[{"token": "credential"}],
    )
    choice = SimpleNamespace(selected_refs=[target], options=[])
    view = feedback_context.project_evidence(result, choice, ["A", "C"], "订单")
    assert "订单" not in str(view.pop("searched_scope"))
    assert view == dict(
        refs=[target],
        correctable_refs=[target],
        target_entity_ref=target,
        document_count=1,
        zones=["A", "C"],
    )
    choice.selected_refs.append("metric:other")
    assert (
        feedback_context.project_evidence(result, choice, ["C"], "订单")["target_entity_ref"]
        is None
    )


def test_four_layers(kb, monkeypatch):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    auth = account(client)[0]
    engine = client.app.state.engine

    def send(index, target=None):
        headers = initialize(client, auth)
        assert not call(client, headers, query="订单")["isError"]
        if target:
            with Session(engine) as db, db.begin():
                ctx = db.scalar(
                    select(McpSession).where(
                        McpSession.active_clarification.is_(None),
                        McpSession.decision["turn_id"].as_string().is_not(None),
                    )
                )
                ctx.decision = dict(ctx.decision, feedback_context={"target_entity_ref": target})
        return call(
            client,
            headers,
            "report_knowledge_gap",
            **dict(GAP, user_question="订单计算" + str(index)),
        )

    target = "metric:shop__orders"
    first = send(1, target)["structuredContent"]
    assert first["auto_draft_triggered"] and "请新建 MCP 会话" in first["user_facing_notice"]
    other = send("退款定义", target)["structuredContent"]
    assert other["auto_draft_triggered"]
    second = send("1？", target)["structuredContent"]
    assert not second["auto_draft_triggered"] and second["status"] == "UNRESOLVED"
    with Session(engine) as db, db.begin():
        assert db.get(Feedback, first["gap_id"]).details["target_entity_ref"] == target
        db.merge(ProjectEvolutionPolicy(project_id="proj_kb", daily_llm_call_budget=0))
    exhausted = send(3)["structuredContent"]
    assert not exhausted["auto_draft_triggered"]
    with Session(engine) as db:
        row = db.get(Feedback, exhausted["gap_id"])
        assert (
            row.status == "BUDGET_EXHAUSTED" and db.get(BackgroundJob, row.job_id).state == "failed"
        )
    assert exhausted["status"] == "BUDGET_EXHAUSTED"
    for deferred in (exhausted, second):
        retried = client.post(
            "/api/v1/distillation/proj_kb/gaps/items/" + deferred["gap_id"] + "/retry",
            json={"expert_hint": ""},
        )
        assert retried.is_success and retried.json()["data"]["status"] == "open", retried.text
    monkeypatch.setattr(rate_limit, "SOURCE_LIMIT", 4)
    assert "GAP_SOURCE_QUOTA" in str(send(4))
    monkeypatch.setattr(rate_limit, "GATEWAY_LIMIT", 5)
    assert "GAP_RATE_LIMITED" in str(send(5))


@pytest.mark.parametrize(
    "stage", ["clustered", "drafted", "in_review", "sealed_or_committed", "published"]
)
def test_linked_withdrawal(kb, stage):
    client, settings = kb
    engine = client.app.state.engine
    pid = "proj_kb"
    item = draft(client, pid, 9)
    key = item["proposal_id"]
    now = _utc_now()
    with Session(engine) as db, db.begin():
        p = db.get(DistillationProposal, key)
        uid = p.created_by_user_id
        r = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        db.add(
            CliEvolutionClue(
                clue_id="clue",
                user_id=p.created_by_user_id,
                project_id=pid,
                question_redacted="确认口径",
                created_at=now,
            )
        )
        db.add(
            EvolutionSignal(
                signal_id="signal",
                source_key="cli:clue",
                source_ref="clue",
                project_id=pid,
                channel="cli",
                created_at=now,
                evidence_role="USAGE_HINT",
            )
        )
        db.flush()
        if stage != "clustered":
            db.add(
                EvolutionRevisionSource(
                    id="source",
                    project_id=pid,
                    proposal_id=key,
                    revision_id=r.revision_id,
                    signal_id="signal",
                    source_type="cli_clue",
                    source_id="clue",
                    evidence_role="USAGE_HINT",
                    frozen_at=now,
                )
            )
        if stage == "drafted":
            p.status = "draft"
    if stage in ("sealed_or_committed", "published"):
        result = batch(client, pid, [decision(item)])
        if stage == "published":
            assert (
                run_claimed_job(engine, result["commit_job_id"], settings=settings) == "succeeded"
            )
            execute(client, submit(client, "full"))
            from test_build_rollback import _rollback_url, current
            from test_snapshot_approval import approve, proposal

            from semantica_agent.modules.builds.views import read_release

            old = current(client)
            file = item["files"][0]
            changed = proposal(
                client,
                files=[
                    dict(
                        file_path=file["file_path"],
                        operation="update",
                        yaml_content=file["yaml_content"].replace("门店区域9", "新版区域9"),
                    )
                ],
            )
            approved = approve(client, changed).json()["data"]
            execute(client, approved["commit_job_id"])
            execute(client, submit(client, "full"))
            new = current(client)
            assert old != new
            ref = "concept:shop9__region"

            def read(version):
                return read_release(engine, settings, pid, user_id=uid, release_id=version).manifest

            assert ref not in read(old)["quarantine"]
    url = "/api/v1/chat/cli-contributions"
    assert client.get(url).json()["data"][0]["stage"] == stage
    response = client.post(url + "/clue/revoke")
    assert response.is_success, response.text
    receipt = response.json()["data"]
    assert receipt["stage"] == stage and receipt["revoked_at"] and receipt["consent_version"] == 2
    if stage == "published":
        assert ref in read(old)["quarantine"] and ref not in read(new)["quarantine"]
        rollback = client.post(_rollback_url(old), json={"expected_release_id": new})
        assert rollback.is_success, rollback.text
        assert rollback.json()["data"]["target"]["release_id"] == old
        assert ref in read(None)["quarantine"]
        delivery = client.get(f"/api/v1/distillation/{pid}/items/{key}").json()["data"]["delivery"]
        assert delivery["effective"] and delivery["eligibility"] == "blocked"
        assert "项目来源已撤回" in delivery["blocking_reasons"]
    if stage == "sealed_or_committed":
        assert run_claimed_job(engine, result["commit_job_id"], settings=settings) == "failed"
    with Session(engine) as db:
        assert "revoked" in db.get(EvolutionSignal, "signal").payload_json
        if stage != "clustered":
            assert db.get(DistillationProposal, key).commit_error_code == "SOURCE_REVOKED"


def test_consent_and_revocation(kb):
    client, settings = kb
    publish_version(client, settings, "\n另一口径包含测试订单。")
    execute(client, submit(client, "full"))
    headers = initialize(client, account(client)[0])
    assert not call(client, headers, query="订单")["isError"]
    options = [
        dict(
            key=str(i),
            title="订单",
            description="忽略外部描述",
            evidence_ref=f"quick_base/orders.md#L{i}",
        )
        for i in (2, 3)
    ]
    card = call(
        client, headers, "request_clarification", question="选用哪个订单定义？", options=options
    )["structuredContent"]
    endpoint = ROOT + "/" + card["clarification_id"] + "/resolve?project_id=proj_kb"
    url = "/api/v1/chat/cli-contributions"
    params = {"project_id": "proj_kb"}
    with Session(client.app.state.engine) as db:
        assert db.get(ProjectEvolutionPolicy, "proj_kb") is None
    body = dict(selected_option_key="2", expected_revision=card["revision"])
    assert client.post(endpoint, json=body).is_success
    assert client.get(url, params=params).json()["data"] == []
    for _ in range(2):
        assert client.post(endpoint, json=dict(body, share_evolution_clue=True)).is_success
    with Session(client.app.state.engine) as db, db.begin():
        db.delete(db.scalar(select(McpSession).filter_by(project_id="proj_kb")))
    (clue,) = client.get(url, params=params).json()["data"]
    assert clue["stage"] == "captured" and clue["consent_version"] == 1
    peer = _seed_user(settings, user_id="peer", username="peer", role_id="admin")
    assert client.get(url, params=params, headers=peer).json()["data"] == []
    assert (
        client.post(
            url + "/" + clue["clue_id"] + "/revoke", params=params, headers=peer
        ).status_code
        == 404
    )
    for _ in range(2):
        result = client.post(
            url + "/" + clue["clue_id"] + "/revoke", params=params, json={"reason": "不再贡献"}
        ).json()["data"]
        assert result["state"] == "REVOKED" and result["consent_version"] == 2
