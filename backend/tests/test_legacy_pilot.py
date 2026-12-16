"""S14.6 private legacy stores. Intercept HTTP before any network I/O."""

import json
from base64 import b64encode
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.modules.builds import index_http, indexes
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.operations.usecases import _ensure_default_infra_services
from semantica_agent.modules.projects.models import Project

PID = "test_sem108"
ENDPOINTS = dict(
    neo4j="http://sem108-neo:7474",
    milvus="http://sem108-milvus:19530",
    embedding="http://semantica-embedding:8080",
)
PILOT = dict(
    legacy_test_project_id=PID,
    legacy_test_endpoints=ENDPOINTS,
    infra_allowed_host_patterns="sem108-neo,sem108-milvus,semantica-embedding",
)


def create(client, pid):
    response = client.post("/api/v1/projects", json=dict(id=pid, name=pid, type="knowledge_only"))
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_only_explicit_pilot_changes_the_persisted_binding(migrated_settings_factory):
    base, _ = migrated_settings_factory()
    settings = Settings(database_url=base.database_url, app_env="test", **PILOT)
    admin, *_ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        pilot = create(client, PID)
        assert pilot["neo4j_db"] == "test-sem108"
        assert pilot["milvus_collection"] == "test_sem108_chunks"
        assert pilot["status"] == "active"
        other = create(client, "test_sem10_8")
        assert other["neo4j_db"] == "sda_test_sem10_8"
        assert other["milvus_collection"] == "sda_test_sem10_8_chunks"
        engine = client.app.state.engine
        with Session(engine) as db, pytest.raises(ValueError, match="not configured"):
            indexes.index_config(settings, engine, db.get(Project, PID))


def test_pilot_never_redirects_a_preexisting_legacy_release(migrated_settings_factory):
    base, _ = migrated_settings_factory()
    settings = Settings(database_url=base.database_url, app_env="test", **PILOT)
    admin, *_ = _setup_admin_and_member(base)
    with TestClient(create_app(base), headers=admin) as client:
        item = create(client, PID)
        assert item["neo4j_db"] == "sda_test_sem108"
        engine = client.app.state.engine
        with Session(engine) as db:
            project = db.get(Project, PID)
            config = indexes.index_config(base, engine, project)
            version = uuid4().hex
            target = indexes.open_indexes(base, engine, project, config)
            target.write_graph(version, [])
            target.write_vectors(version, [])
            with pytest.raises(ValueError, match="binding"):
                indexes.open_reader(settings, engine, project, config)
            indexes.open_reader(base, engine, project, config).verify(version, [], [])


@pytest.mark.parametrize(
    "overrides",
    [
        dict(app_env="development"),
        dict(app_env="production"),
        dict(app_env="staging"),
        dict(legacy_test_project_id="sem108"),
        dict(legacy_test_project_id="test_sem_"),
        dict(legacy_test_project_id="test_sem-108"),
        dict(legacy_test_project_id="test_sem__108"),
        dict(legacy_test_project_id=None),
        dict(infra_allowed_host_patterns=""),
        dict(legacy_test_endpoints={}),
        dict(legacy_test_endpoints=dict(ENDPOINTS, neo4j=ENDPOINTS["milvus"])),
        dict(legacy_test_endpoints=dict(ENDPOINTS, neo4j="http://user@sem108-neo:7474")),
        dict(legacy_test_endpoints=dict(ENDPOINTS, neo4j="http://sem108-neo:7474/db/other")),
        dict(legacy_test_endpoints=dict(ENDPOINTS, neo4j="http://sem108-neo.invalid:7474")),
    ],
)
def test_pilot_rejects_unsafe_configuration(overrides):
    with pytest.raises(ValueError):
        Settings(**(dict(PILOT, app_env="test") | overrides))


def test_pinned_services_and_legacy_reads(migrated_settings_factory, monkeypatch):
    base, _ = migrated_settings_factory()
    settings = Settings(database_url=base.database_url, app_env="test", **PILOT)
    admin, *_ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        create(client, PID)
        create(client, "other")
        engine = client.app.state.engine
        with Session(engine, expire_on_commit=False) as db:
            project = db.get(Project, PID)
            other = db.get(Project, "other")
            for service in _ensure_default_infra_services(db, ts=datetime.now(UTC)):
                if service.service_id in ENDPOINTS:
                    service.endpoint = ENDPOINTS[service.service_id]
            db.commit()
        calls = []
        keys = {k: uuid4().hex for k in ENDPOINTS}

        def resolve(*args, owner_type, owner_id, purpose):
            assert (owner_type, purpose) == ("platform", "platform_infra_secret")
            calls.append(owner_id)
            return SimpleNamespace(secret=keys[owner_id.removeprefix("infra:")])

        monkeypatch.setattr(indexes, "resolve_credential_secret", resolve)
        version = uuid4().hex
        graph = []
        vectors = []

        def transport(connection, path, headers, body):
            if connection.host == "semantica-embedding":
                assert connection.port == 8080 and path == "/v1/embeddings"
                assert headers["Authorization"] == "Bearer " + keys["embedding"]
                assert body["input"] == ["旧轨试点"]
                return {"data": [{"index": 0, "embedding": [1.0] * config["dim"]}]}
            if connection.host == "sem108-neo":
                assert connection.port == 7474 and path == "/db/test-sem108/tx/commit"
                assert (
                    headers["Authorization"]
                    == "Basic " + b64encode(keys["neo4j"].encode()).decode()
                )
                (statement,) = body["statements"]
                rows = statement["parameters"].get("rows", [])
                graph.extend(rows)
                data = [] if rows else [{"row": [dict(g, links=[])]} for g in graph]
                return {"results": [{"data": data}], "errors": []}
            assert (connection.host, connection.port) == ("sem108-milvus", 19530)
            assert headers["Authorization"] == "Bearer " + keys["milvus"]
            assert body["collectionName"] == "test_sem108_chunks"
            if path == "/v2/vectordb/entities/upsert":
                vectors.extend(body["data"])
                return {"code": 0, "data": {"upsertCount": len(body["data"])}}
            assert path == "/v2/vectordb/entities/query"
            return {"code": 0, "data": vectors}

        monkeypatch.setattr(index_http, "_post_json", transport)
        args = settings, engine, project
        config = indexes.index_config(*args)
        assert config["backend"] == "remote" and "sem108" not in json.dumps(config)
        writer = indexes.open_indexes(*args, config)
        nodes = [dict(id="pilot")]
        chunks = [dict(id="pilot", text="旧轨试点")]
        writer.write_graph(version, nodes)
        writer.write_vectors(version, chunks)
        assert sorted(calls) == ["infra:embedding", "infra:milvus", "infra:neo4j"]
        calls.clear()
        reader = indexes.open_reader(*args, config)
        reader.verify(version, nodes, chunks)
        vectors[-1]["vector"][0] = 0.5
        with pytest.raises(ValueError, match="corrupt"):
            reader.verify(version, nodes, chunks)
        assert sorted(calls) == ["infra:milvus", "infra:neo4j"]
        calls.clear()
        with pytest.raises(ValueError):
            indexes.index_config(settings, engine, other)
        with pytest.raises(ValueError):
            indexes.open_reader(base, engine, project, config)
        project.milvus_collection = other.milvus_collection
        with pytest.raises(ValueError):
            indexes.open_reader(*args, config)
        project.milvus_collection = "test_sem108_chunks"
        with Session(engine) as db:
            db.get(InfraService, "neo4j").endpoint = ENDPOINTS["milvus"]
            db.commit()
        with pytest.raises(ValueError):
            indexes.open_reader(*args, config)
        assert calls == []
