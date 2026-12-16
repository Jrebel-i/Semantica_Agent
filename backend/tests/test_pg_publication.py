"""Exercise S07 through the existing job dispatcher and project APIs on PostgreSQL."""

import json
from datetime import UTC, datetime

import pytest
import test_postgres_projects as sandbox
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_build_incremental import submit
from test_project_pg import BASE, PAYLOAD

from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

pytestmark = sandbox.pytestmark
pg = sandbox.pg
PID = "pg_publication"
URL = f"/api/v1/builds/{PID}/jobs"


def test_pg_full_incremental_restart_and_rollback(pg, tmp_path, monkeypatch):
    client, admin, url, *_ = pg
    state = client.app.state
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "git")
    assert client.post(BASE, json={**PAYLOAD, "id": PID}).is_success
    with admin.begin() as conn:
        uid = conn.scalar(
            text("SELECT created_by FROM projects WHERE project_id=:pid"), dict(pid=PID)
        )

    def current():
        return client.get(URL).json()["data"]["current"]

    def read(version=None):
        return read_release(state.engine, state.settings, PID, user_id=uid, release_id=version)

    def add(name):
        commit_zone_c_file_baseline(
            state.engine,
            PID,
            file_path=f"ontology/{name}.yaml",
            yaml_content=f"""layer: ontology
template_version: 3
concepts:
  - ref: concept:air__{name}
    concept_type: ValueType
    display_name: {name}
    description: 项目定义
    extends: String
    origin: manual
""",
            actor_user_id=uid,
            zone_c_git_root=state.settings.zone_c_git_root,
        )

    from semantica_agent.modules.builds import worker

    def configure(revision):
        now = datetime.now(UTC)
        with Session(admin) as session, session.begin():
            row = session.get(InfraService, "embedding")
            if row is None:
                row = InfraService(
                    service_id="embedding",
                    display_name="fixture",
                    component="test",
                    created_at=now,
                    updated_at=now,
                    version=0,
                )
                session.add(row)
            row.endpoint = "https://fixture.invalid"
            row.params_json = json.dumps(
                dict(model="fixture", model_version=revision, dim=3, batch_size=2)
            )
            row.version += 1

    configure("")
    payload = {"mode": "full", "trigger_reason": "invalid version"}
    assert client.post(URL, json=payload).json()["code"] == "BUILD_INPUT_INVALID"
    configure("v1")
    monkeypatch.setattr(
        worker, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    job = submit(client, "full", URL)
    worker_settings = state.settings.model_copy(
        update={"builder_database_url": url("semantica_builder")}
    )

    def run(job):
        result = run_claimed_job(state.engine, job, settings=worker_settings)
        assert result == "succeeded", client.get(URL).json()["data"]["items"][0]["failure"]

    run(job)
    assert current()["storage_backend"] == "postgresql"
    assert current()["integrity"] == "verified"
    assert not read().manifest["chunks"]
    add("airport")
    run(submit(client, url=URL))
    old = read()
    assert old.manifest["chunks"]
    api = f"/api/v1/retrieval/{PID}/debug-search"
    query = dict(
        query="airport",
        channels=["exact", "neo4j_bm25", "milvus_vector", "dim_values", "c_graph"],
        rerank_enabled=False,
    )
    from semantica_agent.modules.builds import indexes

    monkeypatch.setattr(indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3]])
    found = client.post(api, json=query)
    assert found.is_success, found.text
    result = found.json()["data"]
    assert result["storage_backend"] == "postgresql"
    assert result["channels"] == ["exact", "lexical", "vector", "dim_values", "c_graph"]
    first = result["hits"][0]
    assert first["ref"] == "concept:air__airport"
    assert first["scores"].keys() >= {"exact", "lexical", "vector", "c_graph"}
    assert first["score"] == pytest.approx(4.5 / 61)
    assert client.post(api, json={**query, "zones": ["A"]}).json()["data"]["hits"] == []

    add("terminal")
    latest = submit(client, url=URL)
    run(latest)
    new = read()
    assert current()["reused_chunks"] == len(old.manifest["chunks"])
    assert submit(client, "full", URL) == latest
    assert read(old.release_id) == old
    historical = client.post(
        api, json={**query, "release_id": old.release_id, "evidence_ref": first["ref"]}
    )
    assert historical.json()["data"]["hits"][0]["evidence"]
    assert client.post(api, json={**query, "backend": "legacy"}).status_code == 409
    path = URL.removesuffix("/jobs") + f"/snapshots/{old.release_id}/rollback"
    preview = client.get(path).json()["data"]
    assert preview["target"]["integrity"] == "verified"
    assert preview["current"]["reused_chunks"] == current()["reused_chunks"]
    assert client.post(path, json=dict(expected_release_id=new.release_id)).is_success
    assert read() == old and read(new.release_id) == new

    state.engine.dispose()
    assert read() == old
    configure("v2")
    assert (
        client.post(URL, json={**payload, "mode": "incremental"}).json()["code"]
        == "FULL_BUILD_REQUIRED"
    )
    changed = submit(client, "full", URL)
    with monkeypatch.context() as patch:
        patch.setattr(
            worker, "open_embedder", lambda *args: lambda texts: [[0, 0, 0] for _ in texts]
        )
        assert run_claimed_job(state.engine, changed, settings=worker_settings) == "failed"
    assert read() == old
    run(submit(client, "full", URL))
    assert current()["reused_chunks"] == 0
    assert read().manifest["index_config"]["model_version"] == "v2"
    assert read(old.release_id) == old

    # Compare independently built full and incremental projections across model upgrades.
    full = read()
    for key in ("graph", "chunks", "dictionary", "evidence", "quarantine"):
        assert full.manifest[key] == new.manifest[key]
    add("departure")
    replay = submit(client, url=URL)

    class WorkerStopped(BaseException):
        pass

    publish = worker._publish
    for after_switch in (False, True):

        def stop(*args, after=after_switch):
            if after:
                publish(*args)
            raise WorkerStopped

        with monkeypatch.context() as patch, pytest.raises(WorkerStopped):
            patch.setattr(worker, "_publish", stop)
            run_claimed_job(state.engine, replay, settings=worker_settings)
        state.engine.dispose()
        if not after_switch:
            assert read() == full
            with admin.begin() as conn:
                conn.execute(
                    text("""
                   UPDATE background_jobs SET lease_until=now()-interval '1 minute'
                    WHERE job_id=:jid
                """),
                    dict(jid=replay),
                )
    published = read()
    assert published.release_id != full.release_id
    assert run_claimed_job(state.engine, replay, settings=worker_settings) == "not_claimed"
    assert read() == published
    assert current()["job_id"] == replay

    from test_zone_a_policy import change

    policy = URL.removesuffix("/jobs") + "/zone-a-policy"
    check = client.get(policy)
    assert check.is_success, check.text
    candidate = client.post(policy, json=change(check.json()["data"]))
    assert candidate.is_success, candidate.text
    run(candidate.json()["data"]["job_id"])
    assert current()["document_mode"] == "frozen"
    assert not read().a_recall_enabled
    assert not read(published.release_id).a_recall_enabled


def test_legacy_shadow_failure_preserves_reader_and_retry_reuses_same_sources(
    pg, tmp_path, monkeypatch
):
    from semantica_agent.modules.builds import indexes, worker
    from semantica_agent.modules.builds.pg_store import verify_release

    client, admin, url, *_ = pg
    state = client.app.state
    pid = "test_legacy_shadow_long_project"
    endpoint = f"/api/v1/builds/{pid}/jobs"
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "shadow")
    assert client.post(BASE, json={**PAYLOAD, "id": pid, "storage_backend": "legacy"}).is_success
    with admin.begin() as conn:
        uid = conn.scalar(
            text("SELECT created_by FROM projects WHERE project_id=:pid"), dict(pid=pid)
        )

    def change_service(version, service="milvus"):
        with Session(admin) as session, session.begin():
            row = session.get(InfraService, service)
            if row is None:
                now = datetime.now(UTC)
                row = InfraService(
                    service_id=service,
                    display_name="fixture",
                    component="test",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            row.version = version

    change_service(1)

    change_service(1, "embedding")

    def local(settings, engine, project, *, reading=False, pg=None):
        if pg:
            return dict(
                backend="postgresql",
                model="fixture",
                model_version="1",
                dim=2,
                batch_size=2,
                services={},
                preprocessing_version="v1",
                tokenizer_version="v1",
                card_version="v1",
            ), {}
        return dict(
            backend="local", model="test", dim=2, services={"milvus": 1, "embedding": 1}
        ), {}

    monkeypatch.setattr(indexes, "_configuration", local)

    def read(version=None):
        return read_release(state.engine, state.settings, pid, user_id=uid, release_id=version)

    def execute():
        job = submit(client, "full", endpoint)
        settings = state.settings.model_copy(
            update={"builder_database_url": url("semantica_builder")}
        )
        return run_claimed_job(state.engine, job, settings=settings)

    assert execute() == "succeeded"
    original = read()
    monkeypatch.setattr(state.settings, "pg_shadow_project_ids", [pid])

    def offline(*args):
        raise ValueError("unavailable")

    monkeypatch.setattr(worker, "open_embedder", offline)
    assert execute() == "failed"
    assert read() == original
    monkeypatch.setattr(
        worker, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    assert execute() == "succeeded"
    new = read()
    assert (
        new.release_id != original.release_id and new.manifest["index_config"]["backend"] == "local"
    )
    assert new.manifest["pg_shadow"]["backend"] == "postgresql"
    assert read(original.release_id) == original
    verify_release(state.engine, uid, pid, new.release_id, new.manifest)
    api = f"/api/v1/retrieval/{pid}/debug-search"
    for backend in ("legacy", "postgresql"):
        response = client.post(api, json=dict(query="empty", channels=["lexical"], backend=backend))
        assert response.is_success, response.text
        assert response.json()["data"]["storage_backend"] == backend
        assert response.json()["data"]["release_id"] == new.release_id

    def promote(version, mode="full"):
        return client.post(
            endpoint,
            json=dict(mode=mode, trigger_reason="试点核验通过", promote_shadow_release=version),
        )

    assert promote(new.release_id).status_code == 409
    monkeypatch.setattr(state.settings, "legacy_test_project_id", pid)
    monkeypatch.setattr(state.settings, "app_env", "test")
    assert promote(original.release_id).status_code == 409
    assert promote(new.release_id, "incremental").status_code == 409
    response = promote(new.release_id)
    assert response.is_success, response.text
    trial = response.json()["data"]
    assert trial["storage_backend"] == "postgresql"
    assert read() == new
    settings = state.settings.model_copy(update={"builder_database_url": url("semantica_builder")})
    disabled = settings.model_copy(update={"pg_shadow_project_ids": []})
    assert run_claimed_job(state.engine, trial["job_id"], settings=disabled) == "failed"
    assert read() == new
    publish = worker._publish

    def rotate(*args):
        change_service(2)
        return publish(*args)

    with monkeypatch.context() as m:
        m.setattr(worker, "_publish", rotate)
        clash = promote(new.release_id)
        assert clash.is_success
        assert (
            run_claimed_job(state.engine, clash.json()["data"]["job_id"], settings=settings)
            == "failed"
        )
        assert read() == new
    change_service(1)
    retry = promote(new.release_id)
    assert retry.is_success, retry.text
    assert (
        run_claimed_job(state.engine, retry.json()["data"]["job_id"], settings=settings)
        == "succeeded"
    )
    active = read()
    assert active.storage_backend == "postgresql"
    with admin.connect() as conn:
        assert (
            conn.scalar(
                text(
                    "SELECT count(*) FROM auth_audit_logs WHERE project_id=:pid "
                    "AND release_id=:rid AND action='backend_promoted'"
                ),
                dict(pid=pid, rid=active.release_id),
            )
            == 1
        )
    assert active.release_id != new.release_id and read(new.release_id) == new
    assert promote(active.release_id).status_code == 409
    assert submit(client, "full", endpoint) == retry.json()["data"]["job_id"]
    path = endpoint.removesuffix("/jobs") + f"/snapshots/{new.release_id}/rollback"
    from semantica_agent.modules.builds import rollback

    verify = rollback.verify_published

    def late_rotation(*args):
        verify(*args)
        change_service(2)

    with monkeypatch.context() as m:
        m.setattr(rollback, "verify_published", late_rotation)
        rejected = client.post(path, json=dict(expected_release_id=active.release_id))
        assert rejected.status_code == 409 and rejected.json()["code"] == "BUILD_CONFIG_CHANGED"
        assert read() == active
    change_service(1)
    change_service(2, "embedding")
    assert client.post(path, json=dict(expected_release_id=active.release_id)).is_success
    assert read() == new and read(active.release_id) == active
    monkeypatch.setattr(state.settings, "pg_shadow_project_ids", [])
    reverse = endpoint.removesuffix("/jobs") + f"/snapshots/{active.release_id}/rollback"
    denied = client.post(reverse, json=dict(expected_release_id=new.release_id))
    assert denied.status_code == 409
    assert read() == new
