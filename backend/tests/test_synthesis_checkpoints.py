"""Crash boundaries in a real published synthesis run."""

import pytest
from sqlalchemy.orm import Session
from test_semantic_pipeline import Local, prepare
from test_semantic_pipeline import kb as kb

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.distillation.semantic_pipeline import analyze


class Interruption(BaseException):
    pass


class Crash(Local):
    def complete(self, **kwargs):
        if len(self.requests) == 2:
            raise Interruption
        return super().complete(**kwargs)


@pytest.mark.parametrize("stale_rules", ["semantic-v6", "semantic-v7", "semantic-v8"])
def test_semantic_v9_rejects_stale_checkpoint_before_model_calls(kb, stale_rules):
    from semantica_agent.modules.distillation.semantic_batches import platform
    from semantica_agent.modules.distillation.synthesis_records import configuration

    engine, settings, run = prepare(kb)
    config = configuration(platform(engine, settings))
    assert config["rules"] == "semantic-v9"
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).config = dict(config, rules=stale_rules)
    client = Local()
    result = analyze(engine, settings, run.run_id, client=client)
    assert result.phase == "blocked" and not client.requests
    assert not result.proposal_id and result.config["rules"] == stale_rules


@pytest.mark.parametrize(
    ("parent_version", "expected_calls"), [("semantic-v8", 2), ("semantic-v9", 0)]
)
def test_reanalysis_reuses_only_same_version_verified_batches(kb, parent_version, expected_calls):
    from semantica_agent.modules.distillation.evidence_ledger import discover

    engine, settings, run = prepare(kb)
    parent = analyze(engine, settings, run.run_id, client=Local())
    assert parent.phase == "merged"
    child = discover(
        engine,
        settings,
        user_id=parent.user_id,
        frozen=parent.frozen,
        target=parent.target,
        task_id="another",
    )
    with Session(engine) as db, db.begin():
        previous = db.get(Run, parent.run_id)
        previous.config = dict(previous.config, rules=parent_version)
        current = db.get(Run, child.run_id)
        current.previous_id = parent.run_id
        current.proposal_id = parent.proposal_id
        current.revision = parent.revision
    client = Local()
    result = analyze(engine, settings, child.run_id, client=client)
    assert result.phase == "merged"
    assert len(client.requests) == expected_calls
    assert result.config["rules"] == "semantic-v9"
    with Session(engine) as db:
        assert db.get(Run, parent.run_id).config["rules"] == parent_version


def test_crash_does_not_replay_verified_map_or_silently_rebill(kb):
    engine, settings, run = prepare(kb, 2)
    limits = settings.platform_model_budgets
    limits["qwen-max"] = limits["qwen-max"].model_copy(update={"output": 1350})
    client = Crash()
    with pytest.raises(Interruption):
        analyze(engine, settings, run.run_id, client=client)
    from semantica_agent.modules.distillation.synthesis_records import reconcile

    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        with pytest.raises(AppError) as exc:
            reconcile(db, live, ack=False)
        assert exc.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        reconcile(db, live, ack=True)
    retry = Local()
    done = analyze(engine, settings, run.run_id, client=retry)
    assert done.phase == "merged"
    assert len(retry.requests) == 2
    assert retry.requests[0][1] != client.requests[0][1]
    assert done.usage["requests"] == 5


def dispatch(client, run, key):
    from test_synthesis_control import command, post

    from semantica_agent.modules.jobs.usecases import claim_job

    response = post(client, run, body=command(run.version, key))
    assert response.status_code == 200, response.text
    return claim_job(client.app.state.engine, response.json()["data"]["job_id"])


def test_next_allocation_preserves_six_batches_and_reduces_all_seven(kb):
    engine, settings, run = prepare(kb, 7)
    limits = settings.platform_model_budgets
    limits["qwen-max"] = limits["qwen-max"].model_copy(update={"output": 1350})
    client = Local()
    stopped = analyze(
        engine, settings, run.run_id, client=client, job=dispatch(kb[0], run, "first")
    )
    assert stopped.phase == "blocked" and len(client.requests) == 12
    job = dispatch(kb[0], stopped, "continue")
    done = analyze(engine, settings, run.run_id, client=client, job=job)
    assert done.phase == "merged" and len(client.requests) == 14
    assert done.usage["requests"] == 14 and done.usage["batches"] == 7
    with pytest.raises(AppError):
        analyze(engine, settings, run.run_id, client=client, job=job)


def test_worker_issues_separate_preview_without_replacing_human_files(kb):
    from test_snapshot_approval import QUEUE, proposal

    engine, settings, run = prepare(kb)
    old = proposal(kb[0])
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.proposal_id = old["proposal_id"]
        live.revision = 1
    job = dispatch(kb[0], run, "linked")
    done = analyze(engine, settings, run.run_id, client=Local(), job=job)
    assert done.phase == "merged"
    path = QUEUE + "/items/" + old["proposal_id"]
    preview = kb[0].get(path + "/re-reason").json()["data"]
    assert preview and preview["preview_id"].startswith("synth_")
    assert kb[0].get(path + "/revisions/2").status_code != 200


def test_lost_reply_is_visible_before_explicit_retry(kb):
    from test_synthesis_control import command, post
    from test_synthesis_router import ROOT

    engine, settings, run = prepare(kb)

    class Unknown(Local):
        def complete(self, **kwargs):
            raise TimeoutError

    job = dispatch(kb[0], run, "send")
    done = analyze(engine, settings, run.run_id, client=Unknown(), job=job)
    detail = kb[0].get(ROOT + run.run_id).json()["data"]
    assert detail["uncertain_batches"] == 1 and detail["usage"]["requests"] == 1
    assert len(detail["unconfirmed_request_ids"]) == 1
    assert post(kb[0], done, body=command(done.version, "unconfirmed")).status_code == 409
    response = post(
        kb[0], done, body=command(done.version, "confirmed") | dict(retry_uncertain=True)
    )
    assert response.status_code == 200


def test_rejected_model_output_is_not_a_lost_receipt(kb):
    from test_synthesis_router import ROOT

    engine, settings, run = prepare(kb)

    class Invalid(Local):
        def complete(self, **kw):
            super().complete(**kw)
            return {"source_coverage": []}

    result = analyze(
        engine, settings, run.run_id, client=Invalid(), job=dispatch(kb[0], run, "invalid")
    )
    assert result.phase == "blocked"
    assert kb[0].get(ROOT + run.run_id).json()["data"]["uncertain_batches"] == 0
