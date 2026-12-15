"""Isolation, completeness and configuration checks on candidate releases."""

import json
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.builds.indexes import index_config, open_indexes, open_reader
from semantica_agent.modules.projects.models import Project, ProjectStoreRecord
from semantica_agent.modules.projects.provisioner import DatabaseBackedStorageProvisioner


def provision(engine, name):
    project = Project(
        project_id=name,
        neo4j_db=f"sda_{name}",
        milvus_collection=f"sda_{name}_chunks",
        owner_token=uuid4().hex,
    )
    stores = DatabaseBackedStorageProvisioner(engine)
    stores.provision_graph_db(project.neo4j_db, project_id=name, owner_token=project.owner_token)
    stores.provision_vector_collection(
        project.milvus_collection, project_id=name, owner_token=project.owner_token
    )
    return project


@pytest.fixture
def setup(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        yield settings, engine, provision(engine, "alpha")
    finally:
        engine.dispose()


def test_readback_scoped_to_project_and_version(setup):
    settings, engine, alpha = setup
    beta = provision(engine, "beta")
    old, new = uuid4().hex, uuid4().hex
    releases = [(alpha, old, "旧口径"), (alpha, new, "新口径"), (beta, old, "另一项目")]
    for project, version, text in releases:
        args = settings, engine, project
        target = open_indexes(*args, index_config(*args))
        target.write_graph(version, [{"id": "same", "definition": text}])
        target.write_vectors(version, [{"id": "same", "text": text}])
    for project, version, text in releases:
        args = settings, engine, project
        target = open_reader(*args, index_config(*args))
        assert target.read_graph(version) == [{"id": "same", "definition": text}]
        assert target.read_vectors(version) == [{"id": "same", "text": text}]


def test_empty_index_still_requires_both_writes(setup):
    target = open_indexes(*setup, index_config(*setup))
    version = uuid4().hex
    target.write_graph(version, [])
    with pytest.raises(ValueError):
        target.verify(version, [], [])
    target.write_vectors(version, [])
    target.verify(version, [], [])


def test_wrong_content_and_corrupt_vector_cannot_publish(setup):
    _, engine, project = setup
    target = open_indexes(*setup, index_config(*setup))
    version = uuid4().hex
    chunks = [{"id": "one", "text": "口径"}]
    target.write_graph(version, [])
    target.write_vectors(version, chunks)
    target.verify(version, [], chunks)
    with pytest.raises(ValueError):
        target.verify(version, [], [{"id": "one", "text": "另一口径"}])
    with Session(engine) as session:
        row = session.get(
            ProjectStoreRecord, ("vector_collection", project.milvus_collection, version)
        )
        data = json.loads(row.payload_json)
        data["rows"][0]["vector"][0] += 0.5
        row.payload_json = json.dumps(data)
        session.commit()
    with pytest.raises(ValueError):
        target.verify(version, [], chunks)


def test_drift_and_wrong_ownership_block_open(setup):
    config = index_config(*setup)
    with pytest.raises(ValueError):
        open_indexes(*setup, {**config, "model": "changed"})
    setup[2].owner_token = uuid4().hex
    with pytest.raises(AppError):
        open_indexes(*setup, config)


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_no_local_fallback_outside_development(setup, app_env):
    settings, engine, project = setup
    settings.app_env = app_env
    with pytest.raises(ValueError):
        index_config(settings, engine, project)


def test_platform_services_pinned_and_allowed_before_resolving_secrets(setup, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from semantica_agent.modules.builds import indexes
    from semantica_agent.modules.operations.usecases import _ensure_default_infra_services

    settings, engine, _ = setup
    with Session(engine) as session:
        for row in _ensure_default_infra_services(session, ts=datetime.now(UTC)):
            row.endpoint = f"https://{row.service_id}.invalid"
        session.commit()
    calls = []

    def fake_resolve(*args, **kwargs):
        assert kwargs["owner_type"] == "platform"
        assert kwargs["purpose"] == "platform_infra_secret"
        calls.append(kwargs["owner_id"])
        return SimpleNamespace(secret=uuid4().hex)

    monkeypatch.setattr(indexes, "resolve_credential_secret", fake_resolve)
    config = index_config(*setup)
    assert ".invalid" not in json.dumps(config)
    assert config["services"] == {"neo4j": 1, "milvus": 1, "embedding": 1}
    open_indexes(*setup, config)
    assert sorted(calls) == ["infra:embedding", "infra:milvus", "infra:neo4j"]
    calls.clear()
    from semantica_agent.modules.operations.models import InfraService

    with Session(engine) as session:
        session.delete(session.get(InfraService, "embedding"))
        session.commit()
    indexes.open_reader(*setup, config)
    assert sorted(calls) == ["infra:milvus", "infra:neo4j"]
    calls.clear()
    with pytest.raises(ValueError):
        open_indexes(*setup, config)
    settings.infra_allowed_host_patterns = "restricted.invalid"
    with pytest.raises(AppError):
        indexes.open_reader(*setup, config)
    assert calls == []


def test_pg_embedding_rejects_service_reporting_a_different_model_revision(monkeypatch):
    from semantica_agent.modules.builds.index_http import RemoteStores

    config = {"backend": "postgresql", "model": "fixture", "model_version": "stable"}
    service = RemoteStores(Project(), config, {}, {})
    response = {"model_version": "other", "data": [{"index": 0, "embedding": [1, 2]}]}
    monkeypatch.setattr(service, "_post", lambda *args: response)
    with pytest.raises(ValueError, match="revision"):
        service.embed(["card"])
