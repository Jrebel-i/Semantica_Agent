"""S16.4 authenticated run control through real publications and the persistent S01 outbox."""

import json

from sqlalchemy import select
from test_document_snapshots import kb as kb
from test_synthesis_router import ROOT
from test_synthesis_router import published as published

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.jobs.models import BackgroundJob


def command(version=1, key="first"):
    return dict(expected_version=version, idempotency_key=key)


def post(client, run, action="resume", body=None, **kwargs):
    return client.post(
        ROOT + run.run_id + "/" + action, json=body if body is not None else command(), **kwargs
    )


def test_resume_replays_only_same_version_and_pause_fences_old_job(published):
    client, _, args, run = published
    factory = create_session_factory(args["engine"])
    with factory.begin() as db:
        db.get(Run, run.run_id).usage = {"input_tokens": 19}
    resumed = post(client, run)
    assert resumed.status_code == 200
    assert resumed.headers["cache-control"] == "no-store"
    result = resumed.json()["data"]
    assert result["version"] == 2 and result["phase"] == "queued"
    assert post(client, run).json()["data"] == result
    assert post(client, run, "pause", command(2)).status_code == 409
    stale = post(client, run, body=command(1, "other"))
    assert stale.status_code == 409 and stale.json()["data"]["version"] == 2
    assert post(client, run, body=command(2, "duplicate")).status_code == 409
    assert client.get(ROOT + run.run_id).json()["data"]["available_actions"] == ["pause", "cancel"]
    with factory() as db:
        job = db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "synthesis")).one()
        assert job.job_id == result["job_id"] and job.user_id == args["user_id"]
        assert job.dedupe_key == run.run_id + ":2" and job.input_version == "2"
        assert json.loads(job.payload_json) == dict(run_id=run.run_id, version=2)
    paused = post(client, run, "pause", command(2, "stop")).json()["data"]
    assert paused["phase"] == "paused" and paused["version"] == 3 and paused["job_id"] is None
    assert post(client, run, "pause", command(2, "stop")).json()["data"] == paused
    assert post(client, run).json()["data"] == result
    again = post(client, run, body=command(3, "restart")).json()["data"]
    assert again["job_id"] != result["job_id"] and again["version"] == 4
    with factory() as db:
        current = db.get(Run, run.run_id)
        assert current.usage == {"input_tokens": 19} and current.task_id == run.task_id
        assert current.frozen == run.frozen
        old = db.get(BackgroundJob, result["job_id"])
        assert old.state == "failed" and old.lease_token is None and old.lease_until is None


def test_reanalyze_current_publication_once_even_after_old_snapshot_expires(published):
    from test_document_snapshots import publish_version
    from test_frozen_sources import publish

    from semantica_agent.modules.distillation.evidence_ledger import Evidence

    client, _, args, run = published
    latest = publish_version(client, args["settings"], "追加限定")
    release = publish(client)
    assert post(client, run).status_code == 409
    result = post(client, run, "reanalyze")
    assert result.status_code == 200
    child = result.json()["data"]
    assert child["previous_id"] == run.run_id and child["synthesis_run_id"] != run.run_id
    assert post(client, run, "reanalyze").json()["data"] == child
    assert post(client, run, "reanalyze", command(1, "new")).status_code == 409
    with create_session_factory(args["engine"])() as db:
        old = db.get(Run, run.run_id)
        new = db.get(Run, child["synthesis_run_id"])
        assert old.frozen == run.frozen and old.version == 2 and old.phase == "discovered"
        assert new.task_id != old.task_id and new.phase == "queued" and new.version == 2
        assert new.frozen["release_id"] == release["release_id"]
        rows = list(db.scalars(select(Evidence).filter_by(run_id=new.run_id)))
        assert latest["version_id"] in {e.anchor["version_id"] for e in rows}
        assert (
            db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "synthesis")).one().job_id
            == child["job_id"]
        )


def test_concurrent_double_click_and_competing_operator(published):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from test_zone_c_git_commit import _seed_user_headers

    client, _, args, run = published
    reviewer = _seed_user_headers(
        args["settings"], user_id="reviewer", username="reviewer", role_id="maintainer"
    )
    members = "/api/v1/projects/proj_kb/members"
    admin = dict(user_id=args["user_id"], role_id="admin")

    def replace(entries):
        version = client.get(members).json()["data"]["members_version"]
        assert client.put(members, json=dict(expected_version=version, members=entries)).is_success

    replace([admin, dict(user_id="reviewer", role_id="maintainer")])

    def send(headers):
        gate.wait(timeout=10)
        return post(client, run, headers=headers)

    gate = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(send, [reviewer, reviewer])
    assert a.status_code == b.status_code == 200 and a.json()["data"] == b.json()["data"]
    with create_session_factory(args["engine"])() as db:
        job = db.scalars(select(BackgroundJob).filter_by(kind="synthesis")).one()
        assert job.user_id == "reviewer"
    assert post(client, run).status_code == 409
    stop = post(client, run, "cancel", command(2, "cancel"))
    assert stop.json()["data"]["phase"] == "cancelled"
    with create_session_factory(args["engine"])() as db:
        assert db.get(BackgroundJob, job.job_id).state == "failed"

    def compete(headers):
        gate.wait(timeout=10)
        return post(client, run, body=command(3, "restart"), headers=headers).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, [reviewer, {}])) == [200, 409]
    replace([admin])
    assert post(client, run, headers=reviewer).status_code == 403
    assert post(client, run, "reanalyze", headers=reviewer).status_code == 403


def _legacy_sent_batch(client, factory, run, stage, ordinal):
    from semantica_agent.modules.distillation.synthesis_records import BatchRecord

    with factory.begin() as db:
        db.add(
            BatchRecord(
                run_id=run.run_id,
                stage=stage,
                digest="a" * 64,
                ordinal=ordinal,
                inputs=[],
                state="sent",
            )
        )
    for body in (command(), command() | {"retry_uncertain": True}):
        invalid = post(client, run, body=body)
        assert invalid.status_code == 409 and invalid.json()["code"] == "SYNTHESIS_UNRESOLVED"
        with factory() as db:
            row = db.scalars(select(BatchRecord)).one()
            assert row.state == "sent" and not row.attempts
            assert not db.scalar(select(BackgroundJob).filter_by(kind="synthesis"))

    # d2f78dc persisted this attempt before dispatch, without separate request IDs.
    attempt = dict(job=None, generation=0, version=run.version, request="b" * 32)
    with factory.begin() as db:
        db.scalars(select(BatchRecord)).one().attempts = [attempt]
    return attempt


def test_no_retry_or_key_reuse_without_explicit_ack(published):
    from semantica_agent.modules.distillation.synthesis_records import BatchRecord

    client, _, args, run = published
    factory = create_session_factory(args["engine"])
    attempt = _legacy_sent_batch(client, factory, run, "map", 0)
    blocked = post(client, run)
    assert blocked.status_code == 409 and blocked.json()["code"] == "SYNTHESIS_USAGE_UNCERTAIN"
    acknowledged = command() | {"retry_uncertain": True}
    resumed = post(client, run, body=acknowledged)
    assert (
        resumed.status_code == 200
        and post(client, run, body=acknowledged).json()["data"] == resumed.json()["data"]
    )
    changed = post(client, run)
    assert changed.status_code == 409 and changed.json()["code"] == "SYNTHESIS_VERSION_CHANGED"
    with factory() as db:
        row = db.scalars(select(BatchRecord)).one()
        assert row.state == "retry" and row.attempts == [dict(attempt, reconciled=True)]
        job = db.scalars(select(BackgroundJob).filter_by(kind="synthesis")).one()
        assert job.job_id == resumed.json()["data"]["job_id"]


def test_resume_checks_remaining_budget_without_reset(published):
    from semantica_agent.modules.distillation.budget_ledger import Ledger, Limits

    client, _, args, run = published
    ledger = Ledger(
        args["engine"],
        run.project_id,
        run.task_id,
        run.run_id,
        "a",
        task=Limits(60, 1000, 1000, 1, 1),
    )
    ledger.reserve("one", calls=1, input_tokens=50, output_tokens=60)
    ledger.settle("one", input_tokens=25, output_tokens=36)
    resp = post(client, run)
    assert resp.status_code == 409 and resp.json()["code"] == "SYNTHESIS_BUDGET_EXHAUSTED"
    assert client.get(ROOT + run.run_id).json()["data"]["version"] == 1
    assert ledger.snapshot()["task"]["calls"] == 1


def test_rejects_auth_scope_and_invalid_commands(published):
    from test_zone_c_git_commit import _seed_user_headers

    client, _, args, run = published
    outsider = _seed_user_headers(
        args["settings"], user_id="outsider", username="outsider", role_id="user"
    )
    for action in ("resume", "pause", "cancel", "reanalyze"):
        assert post(client, run, action, headers=outsider).status_code == 403
        assert post(client, run, action, headers={"Authorization": ""}).status_code == 401
        assert post(client, run, action, params={"project_id": "other"}).status_code == 400
        assert (
            post(client, run, action, headers={"X-Semantica-Project": "other"}).status_code == 400
        )
        for body in (
            {},
            command(True),
            command(0),
            command(key="  "),
            command(key="x" * 129),
            command() | {"project_id": "other"},
            command() | {"retry_uncertain": 1},
        ):
            assert post(client, run, action, body).status_code == 422
    assert post(client, run, "pause").status_code == 409
    assert post(client, run, "cancel", command() | {"retry_uncertain": True}).status_code == 409


def test_reanalysis_outbox_failure_rolls_back_new_run_and_version(published, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import synthesis_control
    from semantica_agent.modules.distillation.synthesis_records import Operation

    client, _, args, run = published

    def unavailable(*args, **kwargs):
        raise AppError(status_code=503, code="OUTBOX_UNAVAILABLE", message="任务暂不可用")

    with monkeypatch.context() as scoped:
        scoped.setattr(synthesis_control, "submit_job_in_session", unavailable)
        assert post(client, run, "reanalyze").status_code == 503
    with create_session_factory(args["engine"])() as db:
        assert db.scalars(select(Run)).one().version == 1
        assert not db.scalar(select(Operation))
    assert post(client, run, "reanalyze").status_code == 200


def test_reanalysis_preserves_draft_and_tracks_old_revision(published):
    from test_snapshot_approval import QUEUE, proposal

    client, _, args, run = published
    draft = proposal(client)
    url = QUEUE + "/items/" + draft["proposal_id"]
    old = client.get(url).json()["data"]
    with create_session_factory(args["engine"]).begin() as db:
        live = db.get(Run, run.run_id)
        live.proposal_id = draft["proposal_id"]
        live.revision = old["current_revision"]
        live.phase = "merged"
    assert post(client, run).status_code == 409
    child = post(client, run, "reanalyze").json()["data"]
    with create_session_factory(args["engine"])() as db:
        queued = db.get(Run, child["synthesis_run_id"])
        assert queued.previous_id == run.run_id and queued.proposal_id == draft["proposal_id"]
        assert queued.revision == old["current_revision"]
    assert client.get(url).json()["data"]["manifest_sha256"] == old["manifest_sha256"]


def test_resume_refuses_missing_frozen_source(published):
    client, _, args, run = published
    root = args["settings"].resolved_zone_a_snapshot_root
    root.rename(root.with_name("offline"))
    denied = post(client, run)
    assert denied.status_code == 404 and denied.json()["code"] == "DOC_VERSION_NOT_FOUND"
    with create_session_factory(args["engine"])() as db:
        assert not db.scalar(select(BackgroundJob).filter_by(kind="synthesis"))
        assert db.get(Run, run.run_id).version == 1


def test_archived_project_rejects_control_and_replay(published):
    from semantica_agent.modules.projects.models import Project

    client, _, args, run = published
    assert post(client, run).status_code == 200
    with create_session_factory(args["engine"]).begin() as db:
        db.get(Project, run.project_id).status = "archived"
    for action in ("resume", "pause", "cancel", "reanalyze"):
        denied = post(client, run, action)
        assert denied.status_code == 409 and denied.json()["code"] == "PROJECT_INACTIVE"
        assert not denied.json()["data"]


def test_expired_concept_budget_prevents_retry_and_keeps_checkpoint(published):
    from datetime import timedelta

    from semantica_agent.modules.distillation.budget_ledger import Ledger, _Scope
    from semantica_agent.modules.distillation.synthesis_records import BatchRecord

    client, _, args, run = published
    Ledger(args["engine"], run.project_id, run.task_id, run.run_id, "a")
    factory = create_session_factory(args["engine"])
    with factory.begin() as db:
        scope = db.get(_Scope, (run.project_id, run.task_id, run.run_id, ""))
        scope.started_at -= timedelta(days=1)
    attempt = _legacy_sent_batch(client, factory, run, "verify", 1)
    for key in ("first", "retry"):
        resp = post(client, run, body=command(key=key) | {"retry_uncertain": True})
        assert resp.status_code == 409 and resp.json()["code"] == "SYNTHESIS_BUDGET_EXHAUSTED"
        with factory() as db:
            row = db.scalars(select(BatchRecord)).one()
            assert row.state == "sent" and row.attempts == [attempt]
            assert not db.scalar(select(BackgroundJob).filter_by(kind="synthesis"))
