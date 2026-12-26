"""Exercise S07 through the existing job dispatcher and project APIs on PostgreSQL."""

import json
from datetime import UTC, datetime

import pytest
import test_postgres_projects as sandbox
from native_air import reviewed
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from test_build_incremental import submit
from test_project_pg import BASE, PAYLOAD

from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.operations.models import InfraService

pytestmark = sandbox.pytestmark
pg = sandbox.pg
PID = "pg_publication_long_project"
URL = f"/api/v1/builds/{PID}/jobs"


def test_pg_rules_preserve_long_scopes_and_bound_display_names(pg):
    from test_semantic_extensions import assert_rule_lengths

    client = pg[0]
    project_id = "pg_rule_lengths"
    client.post(BASE, json={**PAYLOAD, "id": project_id}).raise_for_status()
    assert_rule_lengths(client, project_id)


def test_pg_full_incremental_restart_and_rollback(pg, tmp_path, monkeypatch):
    client, admin, url, *_ = pg
    state = client.app.state
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "git")
    assert client.post(BASE, json={**PAYLOAD, "id": PID}).is_success
    with admin.begin() as conn:
        uid = conn.scalar(
            text("SELECT created_by FROM projects WHERE project_id=:pid"), dict(pid=PID)
        )

    def history():
        response = client.get(URL)
        response.raise_for_status()
        return response.json()["data"]

    def current():
        return history()["current"]

    def switch_during_read(change):
        before = history()
        switched = False

        def after_pointer(conn, cursor, statement, *args):
            nonlocal switched
            if (
                not switched
                and "knowledge_current" in statement
                and "knowledge_builds" in statement
            ):
                switched = True
                change()

        event.listen(state.engine, "after_cursor_execute", after_pointer)
        try:
            observed = history()
        finally:
            event.remove(state.engine, "after_cursor_execute", after_pointer)
        assert switched and current() != before["current"]
        assert observed == before

    def read(version=None):
        return read_release(state.engine, state.settings, PID, user_id=uid, release_id=version)

    def add(name):
        reviewed(
            client,
            PID,
            {
                f"ontology/{name}.ontology.yaml": f"""version: 0.3.0.dev0
name: {name}
ontology:
- concept: {name.title()}
  type: ValueType
  extends: [String]
  description: 项目定义
  annotations:
    semantica: {{schema_version: 1, ref: 'concept:air__{name}', display_name: {name}}}
"""
            },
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
        channels=["exact", "lexical", "vector", "dim_values", "c_graph"],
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
    switch_during_read(lambda: run(latest))
    new = read()
    assert current()["reused_chunks"] == len(old.manifest["chunks"])
    assert submit(client, "full", URL) == latest
    assert read(old.release_id) == old
    historical = client.post(
        api, json={**query, "release_id": old.release_id, "evidence_ref": first["ref"]}
    )
    assert historical.json()["data"]["hits"][0]["evidence"]
    assert client.post(api, json={**query, "backend": "legacy"}).status_code == 422
    path = URL.removesuffix("/jobs") + f"/snapshots/{old.release_id}/rollback"
    preview = client.get(path).json()["data"]
    assert preview["target"]["integrity"] == "verified"
    assert preview["current"]["reused_chunks"] == current()["reused_chunks"]

    def restore():
        assert client.post(path, json=dict(expected_release_id=new.release_id)).is_success

    switch_during_read(restore)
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

    # #108. Composite reasons overflowed on long project IDs. Every publication,
    # including recovery and a policy change, needs one structured audit entry.
    with admin.connect() as conn:
        versions = conn.scalars(
            text(
                "SELECT release_id FROM knowledge_builds WHERE project_id=:pid "
                "AND release_id IS NOT NULL ORDER BY release_id"
            ),
            dict(pid=PID),
        ).all()
        audits = conn.execute(
            text(
                "SELECT release_id,reason_code FROM auth_audit_logs WHERE project_id=:pid "
                "AND action IN ('build_published','zone_a_policy_published') ORDER BY release_id"
            ),
            dict(pid=PID),
        ).all()
    assert len(versions) > 1
    assert all(len(f"project={PID};release={rid}") > 64 for rid in versions)
    assert audits == [(rid, None) for rid in versions]
