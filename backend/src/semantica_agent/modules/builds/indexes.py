"""Version-bound candidate writes and complete readback before publication."""

import hashlib
import json
import re
import struct
from itertools import batched

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.modules.credentials.usecases import resolve_credential_secret
from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.operations.usecases import (
    PURPOSE_PLATFORM_INFRA_SECRET,
    validate_infra_endpoint,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.provisioner import DatabaseBackedStorageProvisioner, StoreKind

_SERVICES = ("embedding", "neo4j", "milvus")


def _configuration(
    settings: Settings,
    engine: Engine,
    project: Project,
    *,
    reading: bool = False,
    pg: bool | None = None,
):
    if pg is None:
        pg = project.storage_backend == "postgresql"
    names = ("embedding",) if pg else ("neo4j", "milvus") if reading else _SERVICES
    name = f"sda_{project.project_id}"
    if not pg and (
        not re.fullmatch("[a-z][a-z0-9_]{1,31}", project.project_id)
        or project.neo4j_db != name
        or project.milvus_collection != f"{name}_chunks"
    ):
        raise ValueError("Invalid project index binding")
    with Session(engine) as session:
        services = {
            row.service_id: row
            for row in session.scalars(
                select(InfraService).where(InfraService.service_id.in_(names))
            )
        }
    versions = {key: row.version for key, row in services.items()}
    if (
        not pg
        and settings.app_env in {"development", "test"}
        and engine.dialect.name == "sqlite"
        and not any(row.endpoint for row in services.values())
    ):
        return {"backend": "local", "model": "local-sha256-v1", "dim": 32, "services": {}}, {}
    if pg and (reading or "embedding" not in services or not services["embedding"].endpoint):
        raise ValueError("PostgreSQL builds require an embedding service")
    if any(key not in services or not services[key].endpoint for key in names):
        raise ValueError("Project index services are not configured")
    for key, row in services.items():
        validate_infra_endpoint(key, row.endpoint, settings)
    if reading:
        return {"backend": "remote", "services": versions}, services
    params = json.loads(services["embedding"].params_json)
    if not isinstance(params, dict):
        raise ValueError("Invalid embedding settings")
    model, dim, batch = (params.get(key) for key in ("model", "dim", "batch_size"))
    if (
        not isinstance(model, str)
        or not model.strip()
        or type(dim) is not int
        or not 1 <= dim <= 32768
        or type(batch) is not int
        or batch <= 0
    ):
        raise ValueError("Invalid embedding settings")
    extra = {}
    if pg:
        revision = params.get("model_version")
        if not isinstance(revision, str) or not revision.strip() or dim > 16000:
            raise ValueError("Pinned model version and supported vector dimensions required")
        extra = dict(
            model_version=revision.strip(),
            preprocessing_version="utf8-v1",
            tokenizer_version="mixed-v2",
            card_version="card-v1",
        )
    return {
        **extra,
        "backend": "postgresql" if pg else "remote",
        "model": model,
        "dim": dim,
        "batch_size": min(batch, 64),
        "services": versions,
    }, services


def index_config(settings: Settings, engine: Engine, project: Project) -> dict:
    return _configuration(settings, engine, project)[0]


def pg_config(settings, engine, project):
    return _configuration(settings, engine, project, pg=True)[0]


class LocalStores:
    """SQLite development fixture using the project provisioner's two separate stores."""

    def __init__(self, stores: DatabaseBackedStorageProvisioner, project: Project):
        self.stores = stores
        self.names = {"graph_db": project.neo4j_db, "vector_collection": project.milvus_collection}

    def put(self, kind: StoreKind, version: str, payload: dict):
        self.stores.put_record(
            store_kind=kind, resource_name=self.names[kind], record_key=version, payload=payload
        )

    def get(self, kind: StoreKind, version: str):
        return self.stores.get_record(
            store_kind=kind, resource_name=self.names[kind], record_key=version
        )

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
            if (
                not isinstance(vector, list)
                or len(vector) != config["dim"]
                or not all(
                    type(x) in (float, int) and abs(x) <= 3.4028234663852886e38 for x in vector
                )
            ):
                raise ValueError("Invalid embedding")
            # Milvus persists float32; compare the same precision on readback.
            fmt = f"<{len(vector)}f"
            packed = struct.pack(fmt, *vector)
            if not any(struct.unpack(fmt, packed)):
                raise ValueError("Zero embedding after float32 conversion")
            digest.update(packed)
    return digest.hexdigest()


class MissingIndex(ValueError):
    """A successful read found no records at this version."""


class IndexReader:
    def __init__(self, stores, config: dict):
        self.stores = stores
        self.config = config

    def _records(self, kind: StoreKind, version: str) -> list[dict]:
        _check_version(version)
        payload = self.stores.get(kind, version)
        if payload is None or payload == {"digest": None, "rows": []}:
            raise MissingIndex("No index at this version")
        if not payload or payload["digest"] != _digest(version, self.config, payload["rows"]):
            raise ValueError("Missing or corrupt candidate index")
        return payload["rows"]

    def read_graph(self, version: str) -> list[dict]:
        return [row["source"] for row in self._records("graph_db", version)]

    def verified_vectors(
        self, version: str, graph: list[dict], chunks: list[dict]
    ) -> dict[str, list[float]]:
        records = self._records("vector_collection", version)
        if self.read_graph(version) != graph or [r["source"] for r in records] != chunks:
            raise ValueError("Search index does not match release")
        return {r["source"]["id"]: r["vector"] for r in records}

    def read_vectors(self, version: str) -> list[dict]:
        return [row["source"] for row in self._records("vector_collection", version)]

    def verify(self, version: str, graph: list[dict], chunks: list[dict]):
        if self.read_graph(version) != graph or self.read_vectors(version) != chunks:
            raise ValueError("Candidate index does not match sources")


class Indexes(IndexReader):
    def write_incremental(self, version: str, rows: list[dict], base_version: str) -> int:
        """Build a standalone vector index from the worker's verified, compatible base."""
        if version == base_version:
            raise ValueError("Cannot overwrite the base index")
        base = self._records("vector_collection", base_version)
        by_id = {record["source"]["id"]: record for record in base}
        if len(by_id) != len(base):
            raise ValueError("Duplicate base identifier")
        return self._write("vector_collection", version, rows, by_id)

    def _write(
        self, kind: StoreKind, version: str, rows: list[dict], base: dict | None = None
    ) -> int:
        _check_version(version)
        if len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Duplicate index identifier")
        records = [{"source": row} for row in rows]
        reused = 0
        if kind == "vector_collection":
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
        self._write("graph_db", version, rows)

    def write_vectors(self, version: str, rows: list[dict]):
        self._write("vector_collection", version, rows)


def _open(settings: Settings, engine: Engine, project: Project, config: dict, *, reading: bool):
    pg = config["backend"] == "postgresql"
    current, services = _configuration(settings, engine, project, reading=reading, pg=pg)
    expected = config
    if reading and config["backend"] == "remote":
        expected = {
            "backend": "remote",
            "services": {key: config["services"][key] for key in ("neo4j", "milvus")},
        }
    # Lexical tokenization does not change the embedding service or its input.
    if pg and config.get("tokenizer_version") == "identifiers-v1":
        expected = dict(config, tokenizer_version=current["tokenizer_version"])
    if expected != current:
        raise ValueError("Index configuration changed")
    if config["backend"] != "postgresql":
        provisioner = DatabaseBackedStorageProvisioner(engine)
        provisioner.verify_ownership(
            neo4j_db=project.neo4j_db,
            milvus_collection=project.milvus_collection,
            project_id=project.project_id,
            owner_token=project.owner_token,
        )
    if services:
        from .index_http import RemoteStores

        secrets = {
            name: resolve_credential_secret(
                engine,
                settings,
                owner_type="platform",
                owner_id=f"infra:{name}",
                purpose=PURPOSE_PLATFORM_INFRA_SECRET,
            ).secret
            for name in services
        }
        # A rotated credential must never be sent to a stale endpoint.
        if _configuration(settings, engine, project, reading=reading, pg=pg)[0] != current:
            raise ValueError("Index configuration changed")
        return RemoteStores(project, config, services, secrets)
    if config["backend"] == "postgresql":
        raise ValueError("Embedding service unavailable")
    return LocalStores(provisioner, project)


def open_embedder(settings: Settings, engine: Engine, project: Project, config: dict):
    if config["backend"] != "postgresql":
        raise ValueError("Expected PostgreSQL index configuration")
    return _open(settings, engine, project, config, reading=False).embed


def open_indexes(settings: Settings, engine: Engine, project: Project, config: dict) -> Indexes:
    return Indexes(_open(settings, engine, project, config, reading=False), config)


def open_reader(settings: Settings, engine: Engine, project: Project, config: dict) -> IndexReader:
    """Read a pinned release without requiring its embedding service to remain active."""
    return IndexReader(_open(settings, engine, project, config, reading=True), config)


def verify_published(
    engine, settings, project, user_id, version, inputs, permission="builds:manage", *, search=False
):
    """Use the backend frozen by this release even while a second copy is being built."""
    if inputs["index_config"]["backend"] == "postgresql":
        from .pg_store import verify_release

        verify_release(engine, user_id, project.project_id, version, inputs, permission=permission)
        return None
    reader = open_reader(settings, engine, project, inputs["index_config"])
    if search:
        return reader.verified_vectors(version, inputs["graph"], inputs["chunks"])
    reader.verify(version, inputs["graph"], inputs["chunks"])
    return None
