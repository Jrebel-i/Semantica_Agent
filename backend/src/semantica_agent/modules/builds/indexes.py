"""Version-bound candidate writes and complete readback before publication."""

import hashlib
import json
import re
import struct
from itertools import batched

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.modules.credentials.usecases import resolve_credential_secret
from semantica_agent.modules.operations.embedding import embedding_config
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.operations.usecases import (
    PURPOSE_PLATFORM_INFRA_SECRET,
    validate_infra_endpoint,
)
from semantica_agent.modules.projects.models import Project

from .index_http import ModelClient, checked_vector_peak
from .local_fixture import fixture_config


def _configuration(settings: Settings, engine: Engine, project: Project):
    if project.storage_backend != "postgresql":
        raise ValueError("Unsupported project storage")
    if engine.dialect.name == "sqlite" and settings.app_env in {"development", "test"}:
        return fixture_config(), None
    with Session(engine) as session:
        service = session.get(InfraService, "embedding")
        if not service or not service.endpoint:
            raise ValueError("PostgreSQL builds require an embedding service")
        validate_infra_endpoint("embedding", service.endpoint, settings)
        params = json.loads(service.params_json)
        if not isinstance(params, dict):
            raise ValueError("Invalid embedding settings")
        return embedding_config(params, {"embedding": service.version}), service


def index_config(settings: Settings, engine: Engine, project: Project) -> dict:
    return _configuration(settings, engine, project)[0]


def lock_versions(session, config):
    versions = config["services"]

    if versions:
        services = session.scalars(
            select(InfraService)
            .where(InfraService.service_id.in_(versions))
            .order_by(InfraService.service_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if {row.service_id: row.version for row in services} != versions:
            raise AppError.conflict("BUILD_CONFIG_CHANGED", "索引配置已变化")


class LocalStores:
    """SQLite fixture only. Production candidates always live in the PG search schema."""

    def __init__(self, engine, project_id):
        self.engine = engine
        self.project_id = project_id

    def put(self, kind: str, version: str, payload: dict):
        with self.engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO fixture_indexes(project_id,version,kind,payload)"
                    " VALUES (:pid,:version,:kind,:payload)"
                ),
                dict(pid=self.project_id, version=version, kind=kind, payload=json.dumps(payload)),
            )

    def get(self, kind: str, version: str):
        with self.engine.connect() as db:
            data = db.scalar(
                text(
                    "SELECT payload FROM fixture_indexes "
                    "WHERE project_id=:pid AND version=:version AND kind=:kind"
                ),
                dict(pid=self.project_id, version=version, kind=kind),
            )
            return json.loads(data) if data else None

    def embed(self, texts: list[str]):
        return [[(b - 128) / 128 for b in hashlib.sha256(text.encode()).digest()] for text in texts]


def _check_version(version: str):
    if not re.fullmatch("[0-9a-f]{32}", version):
        raise ValueError("Invalid index version")


def _digest(version: str, config: dict, rows: list[dict]) -> str:
    digest = hashlib.sha256()
    digest.update(json.dumps([version, config], sort_keys=True).encode())
    for row in rows:
        digest.update(json.dumps(row["source"], sort_keys=True, allow_nan=False).encode())
        if "vector" in row:
            vector = row["vector"]
            checked_vector_peak(
                vector, config["dim"], zero_error="Zero embedding after float32 conversion"
            )
            digest.update(struct.pack(f"<{len(vector)}f", *vector))
    return digest.hexdigest()


class MissingIndex(ValueError):
    """A successful read found no records at this version."""


class IndexReader:
    def __init__(self, stores, config: dict):
        self.stores = stores
        self.config = config

    def _records(self, kind: str, version: str) -> list[dict]:
        _check_version(version)
        payload = self.stores.get(kind, version)
        if payload is None or payload == {"digest": None, "rows": []}:
            raise MissingIndex("No index at this version")
        if not payload or payload["digest"] != _digest(version, self.config, payload["rows"]):
            raise ValueError("Missing or corrupt candidate index")
        return payload["rows"]

    def read_graph(self, version: str) -> list[dict]:
        return [row["source"] for row in self._records("graph", version)]

    def verified_vectors(
        self, version: str, graph: list[dict], chunks: list[dict]
    ) -> dict[str, list[float]]:
        records = self._records("vectors", version)
        if self.read_graph(version) != graph or [r["source"] for r in records] != chunks:
            raise ValueError("Search index does not match release")
        return {r["source"]["id"]: r["vector"] for r in records}

    def read_vectors(self, version: str) -> list[dict]:
        return [row["source"] for row in self._records("vectors", version)]

    def verify(self, version: str, graph: list[dict], chunks: list[dict]):
        if self.read_graph(version) != graph or self.read_vectors(version) != chunks:
            raise ValueError("Candidate index does not match sources")


class Indexes(IndexReader):
    def write_incremental(self, version: str, rows: list[dict], base_version: str) -> int:
        """Build a standalone vector index from the worker's verified, compatible base."""
        if version == base_version:
            raise ValueError("Cannot overwrite the base index")
        base = self._records("vectors", base_version)
        by_id = {record["source"]["id"]: record for record in base}
        if len(by_id) != len(base):
            raise ValueError("Duplicate base identifier")
        return self._write("vectors", version, rows, by_id)

    def _write(self, kind: str, version: str, rows: list[dict], base: dict | None = None) -> int:
        _check_version(version)
        if len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Duplicate index identifier")
        records = [{"source": row} for row in rows]
        reused = 0
        if kind == "vectors":
            if base:
                for record in records:
                    source = record["source"]
                    old = base.get(source["id"])
                    if old and old["source"] == source:
                        record["vector"] = old["vector"]
                        reused += 1

            pending = (record for record in records if "vector" not in record)
            for batch in batched(pending, self.config.get("batch_size", 64)):
                vectors = self.stores.embed([record["source"]["text"] for record in batch])
                for record, vector in zip(batch, vectors, strict=True):
                    record["vector"] = vector
        self.stores.put(
            kind, version, {"rows": records, "digest": _digest(version, self.config, records)}
        )
        return reused

    def write_graph(self, version: str, rows: list[dict]):
        self._write("graph", version, rows)

    def write_vectors(self, version: str, rows: list[dict]):
        self._write("vectors", version, rows)


def open_embedder(settings: Settings, engine: Engine, project: Project, config: dict):
    current, service = _configuration(settings, engine, project)
    if not service or config["backend"] != "postgresql":
        raise ValueError("Expected PostgreSQL index configuration")
    expected = config
    # Lexical tokenization does not change the embedding service or its input.
    tv = config.get("tokenizer_version")
    if tv == "identifiers-v1" or (
        isinstance(tv, str)
        and tv.split(":", 1)[0] == "mixed-v2"
        and tv.split(":", 1)[1:] == current["tokenizer_version"].split(":", 1)[1:]
    ):
        expected = dict(config, tokenizer_version=current["tokenizer_version"])
    if expected != current:
        raise ValueError("Index configuration changed")

    secret = resolve_credential_secret(
        engine,
        settings,
        owner_type="platform",
        owner_id="infra:embedding",
        purpose=PURPOSE_PLATFORM_INFRA_SECRET,
    ).secret
    if index_config(settings, engine, project) != current:
        raise ValueError("Index configuration changed")
    return ModelClient(config, {"embedding": service}, {"embedding": secret}).embed


def query_embedding(embed, query: str, dim: int, *, pgvector=False) -> list[float]:
    """Enforce the stored vectors' float32 contract before computing cosine similarity."""
    (vector,) = embed([query])
    peak = checked_vector_peak(vector, dim)
    # pgvector accumulates squared components in float32. With <=16,000
    # dimensions these bounds keep the sum normal without altering ordinary input.
    if pgvector and not 2.0**-63 <= peak <= 2.0**56:
        return [v / peak for v in vector]
    return vector


def _fixture(settings, engine, project, config):
    if (
        engine.dialect.name != "sqlite"
        or config["backend"] != "local"
        or index_config(settings, engine, project) != config
    ):
        raise ValueError("Invalid SQLite fixture configuration")
    return LocalStores(engine, project.project_id)


def open_indexes(settings: Settings, engine: Engine, project: Project, config: dict) -> Indexes:
    return Indexes(_fixture(settings, engine, project, config), config)


def open_reader(settings: Settings, engine: Engine, project: Project, config: dict) -> IndexReader:
    """Read a pinned release without requiring its embedding service to remain active."""
    return IndexReader(_fixture(settings, engine, project, config), config)


def verify_published(
    engine, settings, project, user_id, version, inputs, permission="builds:manage", *, search=False
):
    if inputs["index_config"]["backend"] == "postgresql":
        from .pg_store import verify_release

        verify_release(engine, user_id, project.project_id, version, inputs, permission=permission)
        return None
    reader = open_reader(settings, engine, project, inputs["index_config"])
    if search:
        return reader.verified_vectors(version, inputs["graph"], inputs["chunks"])
    reader.verify(version, inputs["graph"], inputs["chunks"])
    return None
