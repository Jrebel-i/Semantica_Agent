"""Review a regenerated proposal against a real local publication, without writing C."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_feedback import GAP, MCP, ROOT
from test_project_mcp import account, call, initialize

from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.investigation import HttpInvestigator
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job

REQUEST = dict(expected_revision=2, expert_hint="按原文核对出票范围")


@pytest.fixture
def review(chat, monkeypatch):
    client, _, _ = setup(chat)
    h = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, h, url=MCP, query="订单口径")["isError"]
    key = call(client, h, "report_knowledge_gap", MCP, **GAP)["structuredContent"]["gap_id"]
    data(client.post(ROOT + "/gaps/items/" + key + "/retry", json={"expert_hint": "核对订单口径"}))
    state = client.app.state
    hints = []

    def complete(self, **kwargs):
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        hints.append(
            json.loads(json.loads(kwargs["request"])["messages"][-1]["content"])["expert_hint"]
        )
        return dict(definition="有效订单需已出票且非测试单。初版", citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", complete)
    with Session(state.engine) as db:
        initial = db.get(Feedback, key).job_id
    assert run_claimed_job(state.engine, initial, settings=state.settings) == "succeeded"
    item = data(client.get(ROOT + "/gaps/items/" + key))
    path = ROOT + "/items/" + item["proposal_id"]
    original = data(
        client.patch(path + "/draft", json=dict(expected_revision=1, summary="人工说明"))
    )
    assert original["current_revision"] == 2

    def run():
        with Session(state.engine) as db:
            job = db.scalars(
                select(BackgroundJob).where(BackgroundJob.kind == "distillation.regenerate")
            ).one()
            assert json.loads(job.payload_json).keys() == {"preview_id"}
            job_id = job.job_id
        return run_claimed_job(state.engine, job_id, settings=state.settings, lease_seconds=120)

    return client, path, run, hints


def test_regenerate_is_an_async_preview_only(review):
    client, path, run, hints = review
    url = path + "/re-reason"
    assert data(client.get(url)) is None
    queued = data(client.post(url, json=REQUEST))
    assert queued["status"] == "queued" and queued["draft"] is None
    assert data(client.post(url, json=REQUEST)) == queued
    assert run() == "succeeded"
    result = data(client.get(url))
    assert result["preview_id"] == queued["preview_id"] and result["status"] == "ready"
    assert result["revision"] == result["draft"]["expected_revision"] == 2
    assert result["draft"]["files"][0]["yaml_content"]
    assert result["draft"]["evidence_items"] and result["draft"]["preview_manifest_sha256"]
    assert hints == ["核对订单口径", REQUEST["expert_hint"]]
    original = data(client.get(path))
    assert original["summary"] == "人工说明" and original["current_revision"] == 2


def test_expired_lease_never_spends_platform_budget(review):
    from semantica_agent.modules.distillation import regeneration
    from semantica_agent.modules.jobs.usecases import claim_job

    client, path, _, hints = review
    state = client.app.state
    data(client.post(path + "/re-reason", json=REQUEST))
    with Session(state.engine) as db:
        job_id = db.scalar(
            select(BackgroundJob.job_id).where(BackgroundJob.kind == "distillation.regenerate")
        )
    expired = claim_job(state.engine, job_id, lease_seconds=-1)
    outcome = regeneration.execute(state.engine, state.settings, expired)
    assert outcome.status == "failed"
    assert hints == ["核对订单口径"]


@pytest.mark.parametrize("microseconds", (-1, 0, 1))
def test_failure_write_requires_live_lease_after_the_final_read(review, monkeypatch, microseconds):
    from datetime import timedelta

    from semantica_agent.modules.distillation import regeneration_worker as worker
    from semantica_agent.modules.distillation.regeneration import Regeneration
    from semantica_agent.modules.jobs.usecases import claim_job

    client, path, _, _ = review
    state = client.app.state
    preview = data(client.post(path + "/re-reason", json=REQUEST))
    query = select(Regeneration).filter_by(preview_id=preview["preview_id"])
    with Session(state.engine) as db:
        job_id = db.scalar(query).job_id
    job = claim_job(state.engine, job_id, lease_seconds=120)
    with Session(state.engine) as db:
        deadline = worker._as_utc(db.get(BackgroundJob, job_id).lease_until)
    now = deadline - timedelta(seconds=1)
    load = worker._load

    def fail_at_write(db, expected, row):
        nonlocal now
        if now < deadline - timedelta(microseconds=1):
            result = load(db, expected, row)
            now = deadline - timedelta(microseconds=1)
            return result
        now = deadline + timedelta(microseconds=microseconds)
        raise ValueError("invalidated while checking the preview")

    monkeypatch.setattr(worker, "_utc_now", lambda: now)
    monkeypatch.setattr(worker, "_load", fail_at_write)
    monkeypatch.setattr(worker, "_investigation", lambda *_: None)
    outcome = worker.run(state.engine, state.settings, job)
    live = microseconds < 0
    assert outcome.error_code == ("REGENERATION_FAILED" if live else "REGENERATION_LEASE_LOST")
    with Session(state.engine) as db:
        row = db.scalar(query)
        assert row.error_code == ("REGENERATION_FAILED" if live else None)
        assert row.draft is None and row.draft_digest is None


def test_timeout_does_not_erase_the_reviewed_draft(review, monkeypatch):
    client, path, run, _ = review
    url = path + "/re-reason"
    data(client.post(url, json=REQUEST))

    def unavailable(*args, **kwargs):
        raise TimeoutError("private response")

    monkeypatch.setattr(HttpInvestigator, "complete", unavailable)
    assert run() == "failed"
    preview = data(client.get(url))
    assert preview["status"] == "failed" and preview["error_code"] and not preview["draft"]
    assert "private response" not in str(preview)
    assert data(client.get(path))["summary"] == "人工说明"


def test_preview_cannot_replace_a_concurrent_manual_edit(review, monkeypatch):
    client, path, run, _ = review
    url = path + "/re-reason"
    data(client.post(url, json=REQUEST))
    original = HttpInvestigator.complete

    def edit(*args, **kwargs):
        data(client.patch(path + "/draft", json=dict(expected_revision=2, summary="其他人新稿")))
        return original(*args, **kwargs)

    monkeypatch.setattr(HttpInvestigator, "complete", edit)
    assert run() == "failed"
    assert data(client.get(url)) is None
    assert data(client.get(path))["summary"] == "其他人新稿"


def test_scope_and_provenance_are_rechecked_before_revealing_a_preview(review):
    client, path, run, _ = review
    url = path + "/re-reason"
    assert client.post(url, json={**REQUEST, "expected_revision": 1}).status_code == 409
    assert (
        client.post(url, json={**REQUEST, "expert_hint": "Bearer not-accepted"}).status_code == 422
    )
    assert client.post(url.replace("kb_gamma", "dw_alpha"), json=REQUEST).status_code == 404
    data(client.post(url, json=REQUEST))
    assert run() == "succeeded"
    with Session(client.app.state.engine) as db, db.begin():
        link = db.scalars(select(Feedback)).one()
        link.details = dict(link.details, proposal_id=None)
    assert client.get(url).status_code == 409
    assert client.post(url, json=REQUEST).status_code == 409


def test_regeneration_never_clears_human_blockers_or_conflict_anchors(review):
    client, path, run, _ = review
    pending = dict(item_id="manual", description="核对未决口径")
    conflict = dict(
        conflict_id="manual",
        side_a=dict(source_ref="出处甲", claim="包含"),
        side_b=dict(source_ref="出处乙", claim="排除"),
    )
    prior = data(client.get(path))
    data(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=2,
                pending_items=[*prior["pending_items"], pending],
                conflicts=[*prior["conflicts"], conflict],
            ),
        )
    )
    url = path + "/re-reason"
    data(client.post(url, json=dict(REQUEST, expected_revision=3)))
    assert run() == "succeeded"
    draft = data(client.get(url))["draft"]
    assert any(
        p["item_id"] == "manual" and p["status"] == "UNRESOLVED" for p in draft["pending_items"]
    )
    human = next(c for c in draft["conflicts"] if c["conflict_id"] == "manual")
    assert human["side_b"]["claim"] == "排除"
    assert human["status"] == "open"


def test_moved_baseline_and_altered_preview_are_not_reusable(review):
    from semantica_agent.modules.distillation.regeneration import Regeneration
    from semantica_agent.modules.projects.models import Project

    client, path, run, _ = review
    url = path + "/re-reason"
    data(client.post(url, json=REQUEST))
    assert run() == "succeeded"
    with Session(client.app.state.engine) as db, db.begin():
        preview = db.scalars(select(Regeneration)).one()
        preview.draft = dict(preview.draft, summary="未经审核的替换")
    assert client.get(url).status_code == 409
    with Session(client.app.state.engine) as db, db.begin():
        db.get(Project, "kb_gamma").git_head = "e" * 40
    assert client.post(url, json=REQUEST).status_code == 409
