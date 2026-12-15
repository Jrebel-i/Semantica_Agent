"""Administrator checks through the disposable #100 cluster, with no external services."""

import test_pg_store as store
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from test_operations_admin import TEST_KEK, FakeInfraHealthChecker

from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
stores = store.stores
BASE = "/api/v1/admin/infra/services"


def _publish(stores, model):
    pid, _, engine, builder = stores
    data = store._build(stores, model=model)
    write_candidate(builder, *data, lambda _: [[1, 0]])
    store._publish(stores, *data)
    with Session(engine) as session, session.begin():
        session.merge(CurrentRelease(project_id=pid, release_id=data[1]))
    return data[1]


def test_live_release_selects_backend_and_preflight_without_legacy_services(sandbox_pg, stores):
    client, admin, url, user, _ = sandbox_pg
    pid, owner, reader, builder = stores
    first = _publish(stores, "v1")
    assert client.post(BASE + "/postgresql/healthcheck", headers=user).status_code == 403
    check = client.post(BASE + "/postgresql/healthcheck")
    assert check.is_success, check.text
    status = check.json()["data"]
    assert status["health_status"] == "healthy"
    assert {"server_version", "vector", "pg_trgm"} <= status["params"].keys()
    assert status["params"]["dimensions"] == [2]
    assert "semantica_runtime" not in check.text and "postgresql+" not in check.text
    assert client.get("/readyz").status_code == 200
    newer = _publish(stores, "v2")

    def profile():
        data = client.get(BASE).json()["data"]
        return next(row for row in data["search_backends"] if row["project_id"] == pid)

    current = profile()
    assert current["release_id"] == newer
    assert current["model_version"] == "v2" and current["backend"] == "postgresql"
    assert current["required_services"] == ["embedding", "postgresql"]
    with Session(reader) as s, s.begin():
        s.get(CurrentRelease, pid).release_id = first
    assert profile()["model_version"] == "v1"
    with admin.begin() as db:
        db.execute(
            text("ALTER TABLE semantica_search.knowledge_embeddings NO FORCE ROW LEVEL SECURITY")
        )
    try:
        checked = client.post(BASE + "/postgresql/healthcheck").json()["data"]
        assert checked["health_status"] == "unhealthy"
        assert "RLS" in checked["last_error"]
        assert client.get("/readyz").status_code == 503
    finally:
        with admin.begin() as db:
            db.execute(
                text("ALTER TABLE semantica_search.knowledge_embeddings FORCE ROW LEVEL SECURITY")
            )
    with admin.begin() as db:
        db.execute(text("GRANT CREATE ON SCHEMA semantica_search TO semantica_runtime"))
    try:
        failure = client.post(BASE + "/postgresql/healthcheck").json()["data"]
        assert failure["health_status"] == "unhealthy" and "角色" in failure["last_error"]
    finally:
        with admin.begin() as db:
            db.execute(text("REVOKE CREATE ON SCHEMA semantica_search FROM semantica_runtime"))
    installer = create_engine(url(""))
    try:
        with installer.begin() as db:
            db.execute(text("DROP EXTENSION pg_trgm"))
        checked = client.post(BASE + "/postgresql/healthcheck").json()["data"]
        assert checked["health_status"] == "unhealthy"
        assert "pg_trgm" in checked["last_error"]
    finally:
        with installer.begin() as db:
            db.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        installer.dispose()


def test_embedding_changes_are_validated_before_probe_and_rebuild(sandbox_pg, stores, monkeypatch):
    from semantica_agent.modules.builds.indexes import pg_config
    from semantica_agent.modules.projects.models import Project

    client, *_ = sandbox_pg
    pid, _, reader, _ = stores
    _publish(stores, "v1")
    monkeypatch.setitem(
        client.app.state._state,
        "settings",
        client.app.state.settings.model_copy(
            update=dict(credential_master_keys=TEST_KEK, credential_active_key_version="v1")
        ),
    )
    checker = FakeInfraHealthChecker()
    monkeypatch.setitem(client.app.state._state, "infra_health_checker", checker)
    base = dict(model="sample", dim=2, model_version="v1", preprocessing_version="v1")
    endpoint = "https://tei.invalid"

    def save(params, version=1, target=endpoint, **credentials):
        return client.put(
            BASE + "/embedding",
            json=dict(endpoint=target, params=params, expected_version=version, **credentials),
        )

    for override in [
        dict(dim=0),
        dict(dim=True),
        dict(dim=16001),
        dict(model_version=" "),
        dict(dictionary_version=[]),
        dict(api_key="private-value"),
    ]:
        response = save(base | override)
        assert response.status_code == 422 and "private-value" not in response.text, response.text
    rejected = save(base, target=endpoint + "?token=private-value")
    assert rejected.status_code == 422 and "private-value" not in rejected.text
    assert not checker.calls
    assert save(base).status_code == 422
    assert not checker.calls
    secret = "private-value"
    saved = save(base, access_secret=secret, secret_action="replace")
    assert saved.is_success and secret not in saved.text
    with Session(reader) as session:
        project = session.get(Project, pid)
        session.expunge(project)
    original = pg_config(client.app.state.settings, reader, project)

    def current():
        return next(
            b for b in client.get(BASE).json()["data"]["search_backends"] if b["project_id"] == pid
        )

    import json

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import digest

    def pin(config):
        with Session(reader) as session, session.begin():
            rid = session.get(CurrentRelease, pid).release_id
            row = session.scalar(select(Build).where(Build.release_id == rid))
            row.manifest = json.dumps(json.loads(row.manifest) | dict(index_config=config))
            row.published_digest = digest(row.manifest)

    pin(original)
    assert not current()["requires_rebuild"]
    pin(original | dict(batch_size=1))
    assert current()["requires_rebuild"]
    pin(original)
    assert save(base, 2).is_success
    assert current()["requires_rebuild"]
    pin(pg_config(client.app.state.settings, reader, project))
    assert not current()["requires_rebuild"]
    assert save(base, 3, access_secret="new-private-value", secret_action="replace").is_success
    assert current()["requires_rebuild"]
    changed = save(base | dict(dictionary_version="dict-2"), 4)
    assert changed.is_success and changed.json()["data"]["requires_rebuild"]
    assert current()["requires_rebuild"]
    updated = pg_config(client.app.state.settings, reader, project)
    assert updated["tokenizer_version"] != original["tokenizer_version"]
    assert save(base | dict(preprocessing_version="v2", model_version="v3"), 5).is_success
    cfg = pg_config(client.app.state.settings, reader, project)
    assert cfg["preprocessing_version"] == "v2" and cfg["model_version"] == "v3"
    assert current()["model_version"] == "v1"
    with reader.begin() as db:
        db.execute(text("UPDATE infra_services SET params_json='{}' WHERE service_id='embedding'"))
        reasons = list(
            db.scalars(
                text("SELECT reason_code FROM auth_audit_logs WHERE action='infra_service_updated'")
            )
        )
    assert any("service=embedding" in reason and "rebuild=1" in reason for reason in reasons)
    before = len(checker.calls)
    failed = client.post(BASE + "/embedding/healthcheck").json()["data"]
    assert failed["health_status"] == "unhealthy" and len(checker.calls) == before


def test_legacy_pointer_retains_legacy_requirements_with_shadow(sandbox_pg, stores):
    import json

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import digest

    client, *_ = sandbox_pg
    pid, _, reader, _ = stores
    live = _publish(stores, "v2")
    job, older, manifest = store._build(stores, model="v1")
    manifest["pg_shadow"] = manifest["index_config"]
    manifest["index_config"] = dict(backend="remote", model="legacy-sample", dim=4)
    with Session(reader) as s, s.begin():
        build = s.get(Build, job.job_id)
        build.storage_backend = "legacy"
        build.stage = "published"
        build.release_id = older
        build.manifest = json.dumps(manifest)
        build.published_digest = digest(build.manifest)
        s.get(CurrentRelease, pid).release_id = older

    def profile():
        return next(
            p for p in client.get(BASE).json()["data"]["search_backends"] if p["project_id"] == pid
        )

    legacy = profile()
    assert legacy["backend"] == "legacy"
    assert legacy["dim"] == 4 and legacy["model"] == "legacy-sample"
    assert legacy["shadow"]["model_version"] == "v1" and legacy["shadow"]["dim"] == 2
    assert legacy["required_services"] == ["embedding", "neo4j", "milvus"]
    with Session(reader) as s, s.begin():
        s.get(Build, job.job_id).manifest = "{}"
    assert profile()["backend"] == "unknown"
    result = client.post(BASE + "/postgresql/healthcheck").json()["data"]
    assert result["health_status"] == "unhealthy" and "清单" in result["last_error"]
    version = next(
        row["version"]
        for row in client.get(BASE).json()["data"]["items"]
        if row["service_id"] == "embedding"
    )
    rejected = client.put(
        BASE + "/embedding",
        json=dict(
            endpoint="https://embedding.invalid",
            expected_version=version,
            params=dict(model="sample", model_version="v1", dim=2),
        ),
    )
    assert rejected.status_code == 422 and "清单" in rejected.text
    with Session(reader) as s, s.begin():
        s.get(CurrentRelease, pid).release_id = live
    assert profile()["backend"] == "postgresql"


def test_rotated_credentials_never_reach_a_stale_target(sandbox_pg, monkeypatch):
    from semantica_agent.modules.operations import usecases

    client, *_ = sandbox_pg
    monkeypatch.setitem(
        client.app.state._state,
        "settings",
        client.app.state.settings.model_copy(
            update=dict(credential_master_keys=TEST_KEK, credential_active_key_version="v1")
        ),
    )
    checker = FakeInfraHealthChecker()
    monkeypatch.setitem(client.app.state._state, "infra_health_checker", checker)
    url = BASE + "/neo4j"

    def save(version, endpoint, **kwargs):
        return client.put(url, json=dict(endpoint=endpoint, expected_version=version, **kwargs))

    old = "https://old.invalid"
    assert save(1, old, access_secret="original", secret_action="replace").is_success
    resolve = usecases.resolve_credential_secret

    def rotate(*args, **kwargs):
        version = next(
            row["version"]
            for row in client.get(BASE).json()["data"]["items"]
            if row["service_id"] == "neo4j"
        )
        assert save(
            version, "https://rotated.invalid", access_secret="new-secret", secret_action="replace"
        ).is_success
        return resolve(*args, **kwargs)

    monkeypatch.setattr(usecases, "resolve_credential_secret", rotate)
    assert client.post(url + "/healthcheck").status_code == 409
    assert save(3, old, secret_action="keep").status_code == 409
    assert [call["endpoint"] for call in checker.calls] == [
        old,
        "https://rotated.invalid",
        "https://rotated.invalid",
    ]
    assert all(call["secret"] != "new-secret" for call in checker.calls if call["endpoint"] == old)
