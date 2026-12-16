"""Isolation, completeness and configuration checks on candidate releases."""

import json
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.builds.indexes import index_config, open_indexes, open_reader
from semantica_agent.modules.projects.models import Project


def provision(engine, name):
    return Project(project_id=name, storage_backend="postgresql")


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

    data = target.stores.get("vectors", version)
    data["rows"][0]["vector"][0] += 0.5
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(
            text(
                "UPDATE fixture_indexes SET payload=:payload "
                "WHERE version=:version AND kind='vectors'"
            ),
            dict(payload=json.dumps(data), version=version),
        )
    with pytest.raises(ValueError):
        target.verify(version, [], chunks)


def test_drift_and_wrong_backend_block_open(setup):
    config = index_config(*setup)
    with pytest.raises(ValueError):
        open_indexes(*setup, {**config, "model": "changed"})
    setup[2].storage_backend = "legacy"
    with pytest.raises(ValueError):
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

    from semantica_agent.modules.operations.models import InfraService

    with Session(engine) as db, db.begin():
        db.get(InfraService, "embedding").params_json = json.dumps(
            dict(model="test", model_version="v1", dim=3, batch_size=4)
        )
    settings.app_env = "staging"
    calls = []

    def fake_resolve(*args, **kwargs):
        assert kwargs["owner_type"] == "platform"
        assert kwargs["purpose"] == "platform_infra_secret"
        calls.append(kwargs["owner_id"])
        return SimpleNamespace(secret=uuid4().hex)

    monkeypatch.setattr(indexes, "resolve_credential_secret", fake_resolve)
    config = index_config(*setup)
    assert ".invalid" not in json.dumps(config)

    assert config["services"] == {"embedding": 1}
    indexes.open_embedder(*setup, config)
    assert calls == ["infra:embedding"]
    calls.clear()
    settings.infra_allowed_host_patterns = "restricted.invalid"
    with pytest.raises(AppError):
        indexes.open_embedder(*setup, config)
    assert calls == []
    with Session(engine) as session, session.begin():
        session.delete(session.get(InfraService, "embedding"))
    with pytest.raises(ValueError):
        indexes.open_embedder(*setup, config)


def test_pg_embedding_rejects_service_reporting_a_different_model_revision(monkeypatch):
    from semantica_agent.modules.builds.index_http import ModelClient

    config = {"backend": "postgresql", "model": "fixture", "model_version": "stable"}
    service = ModelClient(config, {}, {})
    response = {"model_version": "other", "data": [{"index": 0, "embedding": [1, 2]}]}
    monkeypatch.setattr(service, "_post", lambda *args: response)
    with pytest.raises(ValueError, match="revision"):
        service.embed(["card"])
