"""S12. From backend/ run PYTHONPATH=src:tests python -m pytest -qs ../scripts/bench_evaluation.py.

A disposable PostgreSQL project has a real published build and synthetic run
journals. Time authenticated start, polling and rejected actions with test
model discovery and no inference or warehouse calls. Compare responses after normalizing
generated IDs and timestamps.
"""

import json
from datetime import UTC, datetime, timedelta

import test_pg_store as store
from bench_common import measure
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.chat.models import ChatEvent, ChatRun, ChatSession
from semantica_agent.modules.evaluation.cases import CaseRevision
from semantica_agent.modules.evaluation.runs import KIND, Batch, Task, report
from semantica_agent.modules.jobs.business import ready
from semantica_agent.modules.jobs.models import BackgroundJob
from sqlalchemy import insert, select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import DIGEST_PI_V1, TEST_KEK, FakeRunnerVerifier, runner_catalog
from test_chat_sessions import data
from test_eval_runs import START
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
stores = store.stores
NOW = datetime(2026, 1, 2, tzinfo=UTC)
CONFIG = dict(agent_runner="pi", model_id=START["model_id"])
REF = "concept:channel__android_native_client"


def _tasks(db, rid):
    return db.execute(
        select(Task, BackgroundJob)
        .join(BackgroundJob, BackgroundJob.job_id == Task.job_id)
        .where(Task.run_id == rid)
        .order_by(Task.case_id)
    ).all()


def _complete(db, pid, uid, version, rid):
    citation = dict(
        ref=REF,
        zone="C",
        source_path="ontology/air.ontology.yaml",
        anchor="安卓端",
        start_line=10,
        end_line=20,
        release_id=version,
        detail_refs=[],
        detail="安卓原生客户端产生的交易。" * 100,
    )
    for task, job in _tasks(db, rid):
        key = task.turn_id
        sid = "eval_" + key
        db.add(
            ChatSession(
                session_id=sid,
                project_id=pid,
                owner_user_id=uid,
                lifecycle="evaluation",
                title="评测",
                updated_at=NOW,
                **CONFIG,
            )
        )
        db.flush()
        db.add(
            ChatRun(
                run_id=key,
                session_id=sid,
                login_session_id="test",
                user_id=uid,
                project_id=pid,
                message_id=key,
                client_request_id=key,
                fingerprint=key,
                content="安卓端是什么",
                release_id=version,
                backend="postgresql",
                mcp_hash=key,
                model_hash=key,
                context_manifest=dict(evaluation_data_version="sample"),
                is_evaluation=True,
                status="completed",
                seq=1,
                created_at=NOW,
                expires_at=NOW + timedelta(minutes=5),
                **CONFIG,
            )
        )
        db.flush()
        db.add(
            ChatEvent(
                run_id=key,
                seq=1,
                event="tool.result",
                payload=dict(citations=[citation], ranked_refs=[REF], run_id=key, seq=1),
            )
        )
        task.status, task.report = "completed", dict(recall=1.0)
        job.state = "succeeded"


def test_reports(sandbox_pg, stores, monkeypatch):
    client = sandbox_pg[0]
    pid, uid, engine, builder = stores
    state = client.app.state
    monkeypatch.setattr(state.settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(state.settings, "credential_active_key_version", "v1")
    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    build = store._build(stores, overlay=dict(b_version=None, documents={}, mentions=[]))
    write_candidate(builder, *build, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *build)
    version = build[1]
    keys = [f"case-{i:03d}" for i in range(100)]
    with Session(engine) as db, db.begin():
        db.add(CurrentRelease(project_id=pid, release_id=version))
        db.execute(
            insert(CaseRevision),
            [
                dict(
                    project_id=pid,
                    case_id=key,
                    revision=1,
                    actor_id=uid,
                    status="approved",
                    gold=dict(question="安卓端是什么", references=[REF]),
                    created_at=NOW,
                    updated_at=NOW,
                )
                for key in keys
            ],
        )
    root = f"/api/v1/eval/{pid}/runs"
    batches = {}

    def stable(row):
        assert row.pop("project_id") == pid and row.pop("release_id") == version
        number, total, created = batches[row["run_id"]]
        assert row["total"] == total and row.pop("created_at") == created
        row["run_id"] = number
        return row

    def start():
        payload = dict(START, case_ids=keys[:size], client_request_id=str(len(batches)))
        return data(client.post(root, json=payload))

    def started(row):
        key = row["run_id"]
        assert key not in batches and row["unfinished"] == size
        batches[key] = len(batches), size, row["created_at"]
        with Session(engine) as db:
            linked = _tasks(db, key)
            assert [task.case_id for task, _ in linked] == keys[:size]
            for task, job in linked:
                assert (job.kind, job.user_id, job.project_id) == (KIND, uid, pid)
                assert job.state == "pending_dispatch" and job.dedupe_key == task.turn_id + "-infer"
                assert json.loads(job.payload_json) == dict(run_id=key, case_id=task.case_id)
        return stable(row) | {"run_id": "fresh"}

    def detail():
        with Session(engine) as db:
            return report(db, db.get(Batch, rid), state.settings)

    def http_report():
        return stable(data(client.get(path)))

    def history():
        page = data(client.get(root))
        assert page["total"] == len(page["items"]) == len(batches)
        assert [stable(row)["run_id"] for row in page["items"]] == list(
            reversed(range(len(batches)))
        )
        return page

    def reject():
        response = client.post(f"{path}/cases/{keys[0]}/retry")
        assert response.status_code == 409
        return response.json()["code"]

    for size in (1, 100):
        measure(f"eval_start_http_{size}", start, result=started)
        rid = next(reversed(batches))
        path = f"{root}/{rid}"
        with Session(engine) as db:
            jobs = [job for _, job in _tasks(db, rid)]
        pending = measure(
            f"eval_ready_{size}",
            lambda jobs=jobs: [ready(state.engine, job, state.settings) for job in jobs],
        )
        assert pending == [True] * size
        queued = measure(f"eval_queued_http_{size}", http_report)
        assert queued["unfinished"] == size
        with Session(engine) as db, db.begin():
            _complete(db, pid, uid, version, rid)
        done = measure(
            f"eval_report_{size}",
            detail,
            result=lambda value: stable(value.model_dump(mode="json")),
        )
        assert len(done["items"]) == size
        assert all([source["ref"] for source in item["sources"]] == [REF] for item in done["items"])
        assert done["recall"] == dict(value=1.0, denominator=size)
        page = measure(f"eval_report_http_{size}", http_report)
        assert page == done
        assert measure(f"eval_retry_rejected_http_{size}", reject) == "EVAL_SNAPSHOT_CHANGED"
        measure(f"eval_history_http_{sum(b[1] for b in batches.values())}", history)
