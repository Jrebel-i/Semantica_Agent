"""S07 full build API, recovery and release fencing."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _bootstrap_admin_headers

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project

URL = "/api/v1/builds/proj_one/jobs"
FULL = {"mode": "full", "trigger_reason": "首次构建"}


@pytest.fixture
def workspace(migrated_settings_factory, tmp_path):
    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(update={"zone_c_git_root": tmp_path / "git"})
    app = create_app(settings)
    with TestClient(app) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        for pid in ("proj_one", "proj_two"):
            response = client.post(
                "/api/v1/projects",
                json={
                    "id": pid,
                    "name": pid,
                    "type": "knowledge_only",
                    "initial_members": [{"user_id": uid, "role_id": "admin"}],
                },
            )
            assert response.status_code == 201, response.text
        yield client, app.state.engine, settings


def test_full_build_api(workspace):
    client, engine, settings = workspace
    response = client.post(URL, json={**FULL, "mode": "incremental"})
    assert response.json()["code"] == "FULL_BUILD_REQUIRED", response.text
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: client.post(URL, json=FULL), range(2)))
    success, conflict = sorted(replies, key=lambda r: r.status_code)
    assert success.status_code == 200, success.text
    job = success.json()["data"]["job_id"]
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "BUILD_QUEUE_LOCKED"
    assert conflict.json()["data"]["job_id"] == job
    other = URL.replace("one", "two")
    assert client.post(other, json=FULL).status_code == 200
    assert client.get(URL).json()["data"]["active_job_id"] == job
    assert run_claimed_job(engine, job, settings=settings) == "succeeded"
    assert run_claimed_job(engine, job, settings=settings) == "not_claimed"
    page = client.get(URL).json()["data"]
    assert page["current"]["release_id"] and page["current"]["job_id"] == job
    assert page["current"]["b_version"] is None
    assert page["current"]["stage"] == "published"
    assert client.get(other).json()["data"]["current"] is None
    assert client.post(URL, json=FULL).json()["data"]["job_id"] == job
    assert client.get(URL).json()["data"]["total"] == 1
    with create_session_factory(engine).begin() as session:
        session.get(Project, "proj_one").status = "archived"
    assert client.post(URL, json=FULL).status_code == 409


def test_partial_write_takeover_fences_old_worker_and_pins_readers(workspace, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds import sources
    from semantica_agent.modules.builds.indexes import Indexes
    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, engine, settings = workspace
    sessions = create_session_factory(engine)

    def submit():
        return client.post(URL, json=FULL).json()["data"]["job_id"]

    def run(job):
        return run_claimed_job(engine, job, settings=settings)

    first = submit()
    assert run(first) == "succeeded"
    with sessions() as session:
        uid = session.get(BackgroundJob, first).user_id

    def read(version=None, pid="proj_one"):
        return read_release(engine, settings, pid, user_id=uid, release_id=version)

    old = read()
    with pytest.raises(AppError):
        read(old.release_id, "proj_two")

    original = sources.compile_sources

    def next_input(*args, **kwargs):
        inputs = original(*args, **kwargs)
        inputs["graph"] = [
            {"id": "doc", "kind": "document", "zone": "A", "sources": [], "reverse_refs": []}
        ]
        inputs["chunks"] = [{"id": "block", "text": "新文档", "source": "doc"}]
        return inputs

    monkeypatch.setattr(sources, "compile_sources", next_input)
    for side in ("write_graph", "write_vectors"):
        with monkeypatch.context() as isolated:
            isolated.setattr(Indexes, side, lambda *_: None)
            failed = submit()
            assert run(failed) == "failed"
            assert read() == old

    second = submit()
    write = Indexes.write_vectors
    attempts = []

    def takeover(self, version, rows):
        attempts.append(version)
        if len(attempts) == 1:
            assert read() == old
            history = client.get(URL).json()["data"]
            assert history["items"][0]["stage"] == "vectors"
            assert history["items"][0]["graph_count"] == 1
            with sessions.begin() as session:
                session.get(BackgroundJob, second).lease_until = datetime.now(UTC) - timedelta(
                    seconds=1
                )
            assert run(second) == "succeeded"
        write(self, version, rows)

    monkeypatch.setattr(Indexes, "write_vectors", takeover)
    assert run(second) == "stale_lease_rejected"
    new = read()
    assert len(set(attempts)) == 2 and new.release_id == attempts[1]
    assert new.manifest["chunks"][0]["text"] == "新文档"
    assert read(old.release_id) == old
    assert run(second) == "not_claimed"
    page = client.get(URL + "?page=2&page_size=2").json()["data"]
    assert page["total"] == 4 and page["current"]["job_id"] == second
    with sessions.begin() as session:
        job = session.get(BackgroundJob, second)
        assert job.attempt == 2 and job.state == "succeeded"


def test_dispatch_only_owned_builds_and_recheck_access(workspace, monkeypatch):
    from semantica_agent.modules.builds import dispatch
    from semantica_agent.modules.iam.models import IamUser
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job

    client, engine, settings = workspace
    queued = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, job: queued.append(job))
    submit_job(engine, SubmitJobInput(kind="s07_build", dedupe_key="unbound"))
    submit_job(engine, SubmitJobInput(kind="smoke", dedupe_key="other"))
    job = client.post(URL, json=FULL).json()["data"]["job_id"]
    dispatch.dispatch(engine, settings)
    dispatch.dispatch(engine, settings)
    assert queued == [job]
    with create_session_factory(engine).begin() as session:
        uid = session.get(BackgroundJob, job).user_id
        session.get(IamUser, uid).status = "disabled"
    assert run_claimed_job(engine, job, settings=settings) == "failed"
    with create_session_factory(engine)() as session:
        assert session.get(BackgroundJob, job).error_code == "AUTH_TOKEN_EXPIRED"


def test_warehouse_deletions_follow_release_not_unpublished_pull(warehouse):
    import json

    from sqlalchemy import select
    from test_zone_b_publication import BASE, pull

    from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
    from semantica_agent.modules.warehouse.snapshot_store import publish

    client, gw, factory, root = warehouse
    first = pull(client)
    with factory() as session:
        batch = session.get(DtbPullBatch, first["batch_id"])
        tables = list(
            session.scalars(
                select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == batch.batch_id)
            )
        )
        publish(root, json.loads(batch.manifest_json), tables)
    confirmed = client.post(BASE + "/batches/" + first["batch_id"] + "/confirm-import")
    assert confirmed.status_code == 200
    url = URL.replace("one", "dw")
    job = client.post(url, json=FULL).json()["data"]["job_id"]
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    from test_zone_b_publication import CONFIG

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.views import read_release

    # #42. Repeating, undoing or combining changes always compares to the published batch.
    original = gw.tables_rows
    names = [f"hive.{r['database_name']}.{r['table_name']}" for r in original]
    for changed in (1, 1, 3, 2, 0):
        gw.tables_rows = [
            dict(row, grain=["another_key"]) if changed & (1 << i) else row
            for i, row in enumerate(original)
        ]
        expected = [name for i, name in enumerate(names) if changed & (1 << i)]
        assert pull(client)["changed_tables"] == sorted(expected)
    gw.tables_rows = original[:1]
    assert pull(client)["failure_category"] == "circuit_breaker"
    relaxed = dict(
        CONFIG,
        auto_deliver_and_publish=False,
        max_deletions=1,
        max_table_drop_ratio=1,
        max_column_drop_ratio=1,
    )
    assert client.put(BASE + "/config", json=relaxed).is_success
    for missing in range(len(original)):
        gw.tables_rows = original[:missing] + original[missing + 1 :]
        for _ in range(2):
            assert pull(client)["deletion_candidates"] == [names[missing]]
            assert client.get(url).json()["data"]["current"]["b_version"] == first["batch_id"]
    # Replace both published tables while keeping a non-empty snapshot.
    gw.tables_rows = [dict(original[0], table_name="replacement", table_id=103)]
    assert pull(client)["failure_category"] == "deletion_limit_exceeded"

    with factory() as session:
        uid = session.get(Project, "proj_dw").created_by
    assert (
        read_release(state.engine, state.settings, "proj_dw", user_id=uid).manifest["b_version"]
        == first["batch_id"]
    )
    for chosen in ("hive.air_dw", "hive.hotel_dw"):
        body = {**CONFIG, "catalog_whitelist": [chosen], "confirm_scope_change": True}
        assert client.put(BASE + "/config", json=body).is_success
        with pytest.raises(AppError) as error:
            read_release(state.engine, state.settings, "proj_dw", user_id=uid)
        assert error.value.code == "BUILD_SCOPE_CHANGED"


def test_preflight_rejects_changed_inputs_before_writing(workspace, monkeypatch):
    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.modules.builds.indexes import Indexes

    client, engine, settings = workspace
    outsider = _seed_user_headers(
        settings, user_id="usr_view42", username="viewer-42", role_id="user"
    )
    assert client.get(URL, headers=outsider).status_code == 403
    assert client.post(URL, json=FULL, headers=outsider).status_code == 403
    monkeypatch.setattr(Indexes, "write_graph", lambda *_: pytest.fail("stale source sent"))
    for field, value in (
        ("default_dialect", "Doris"),
        ("default_dialect", "Presto"),
        ("git_head", "a" * 40),
    ):
        job = client.post(URL, json=FULL).json()["data"]["job_id"]
        with create_session_factory(engine).begin() as session:
            setattr(session.get(Project, "proj_one"), field, value)
        assert run_claimed_job(engine, job, settings=settings) == "failed"
        assert client.get(URL).json()["data"]["current"] is None
