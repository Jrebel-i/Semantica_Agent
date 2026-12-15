"""Direct, non-redirecting clients for pre-provisioned project DBs and TEI."""

import json
import struct
from base64 import b64encode
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from itertools import batched
from urllib.parse import urlsplit

from semantica_agent.modules.operations.models import InfraService
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.provisioner import StoreKind

_PAGE = 64
_MAX_RESPONSE = 64 * 1024 * 1024


class RemoteStores:
    def __init__(
        self,
        project: Project,
        config: dict,
        services: dict[str, InfraService],
        secrets: dict[str, str],
    ):
        self.database = project.neo4j_db
        self.collection = project.milvus_collection
        self.config = config
        self.services = services
        self._secrets = secrets

    def _post(self, service: str, path: str, body: dict) -> dict:
        url = urlsplit(self.services[service].endpoint)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("Invalid index endpoint")
        secret = self._secrets[service]
        auth = (
            "Basic " + b64encode(secret.encode()).decode()
            if service == "neo4j"
            else "Bearer " + secret
        )
        connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
        headers = {"Content-Type": "application/json", "Authorization": auth}
        if service == "milvus":
            headers["Accept-Type-Allow-Int64"] = "true"
        try:
            return _post_json(
                connection(url.hostname, url.port, timeout=0.8 if service == "rerank" else 20),
                url.path.rstrip("/") + path,
                headers,
                body,
            )
        except (HTTPException, OSError, ValueError):
            raise ValueError("Index request failed") from None

    def rerank(self, query: str, texts: list[str]):
        return self._post("rerank", "/rerank", {"query": query, "texts": texts, "truncate": True})

    def embed(self, texts: list[str]):
        body = {"model": self.config["model"], "input": texts, "encoding_format": "float"}
        response = self._post("embedding", "/v1/embeddings", body)
        return checked_embeddings(self.config, response, len(texts))

    def _cypher(self, statement: str, **parameters):
        body = {"statements": [{"statement": statement, "parameters": parameters}]}
        result = self._post("neo4j", f"/db/{self.database}/tx/commit", body)
        if result["errors"] != []:
            raise ValueError("Graph transaction failed")
        (query,) = result["results"]
        return [item["row"][0] for item in query["data"]]

    def _milvus(self, operation: str, **params):
        result = self._post(
            "milvus",
            f"/v2/vectordb/entities/{operation}",
            {"collectionName": self.collection, **params},
        )
        if result["code"] != 0:
            raise ValueError("Vector store request failed")
        return result["data"]

    def _entities(self, kind: StoreKind, version: str, payload: dict):
        # Ordinal -1 distinguishes an empty completed index from a missing one.
        for ordinal in range(-1, len(payload["rows"])):
            record = payload["rows"][ordinal] if ordinal >= 0 else None
            entity = {
                "version": version,
                "ordinal": ordinal,
                "payload": json.dumps(record["source"], ensure_ascii=False)
                if record
                else payload["digest"],
            }
            if kind == "vector_collection":
                entity["pk"] = f"{version}:{ordinal}"
                entity["vector"] = record["vector"] if record else [1.0] * self.config["dim"]
            elif record:
                entity["item_id"] = record["source"]["id"]
            yield entity

    def put(self, kind: StoreKind, version: str, payload: dict):
        for rows in batched(self._entities(kind, version, payload), _PAGE):
            if kind == "graph_db":
                self._cypher("UNWIND $rows AS row CREATE (n:KnowledgeItem) SET n = row", rows=rows)
            elif self._milvus("upsert", data=rows)["upsertCount"] != len(rows):
                raise ValueError("Incomplete vector write")

        if kind == "graph_db":
            edges = (
                (item["source"]["id"], ref)
                for item in payload["rows"]
                for ref in item["source"].get("sources", [])
            )
            for batch in batched(edges, _PAGE):
                self._cypher(
                    "UNWIND $edges AS edge "
                    "MATCH (a:KnowledgeItem {version: $version, item_id: edge[0]}) "
                    "MATCH (b:KnowledgeItem {version: $version, item_id: edge[1]}) "
                    "CREATE (a)-[:DEPENDS_ON]->(b)",
                    version=version,
                    edges=batch,
                )

    def _page(self, kind: StoreKind, version: str, start: int):
        # Range by ordinal instead of offset so large collections stay pageable.
        if kind == "graph_db":
            return self._cypher(
                "MATCH (n:KnowledgeItem {version: $version}) "
                "WHERE n.ordinal >= $start AND n.ordinal < $end "
                "RETURN n{.*, links: [(n)-[:DEPENDS_ON]->(s) | [s.version, s.item_id]]} "
                "ORDER BY n.ordinal LIMIT $limit",
                version=version,
                start=start,
                end=start + _PAGE,
                limit=_PAGE + 1,
            )
        return self._milvus(
            "query",
            filter=f'version == "{version}" and ordinal >= {start} and ordinal < {start + _PAGE}',
            outputFields=["version", "ordinal", "payload", "vector"],
            limit=_PAGE + 1,
        )

    def get(self, kind: StoreKind, version: str):
        start = -1
        records = []
        digest = None
        while True:
            page = sorted(self._page(kind, version, start), key=lambda row: row["ordinal"])
            if len(page) > _PAGE:
                raise ValueError("Duplicate index rows")
            for ordinal, row in enumerate(page, start):
                if row["ordinal"] != ordinal or row["version"] != version:
                    raise ValueError("Index row mismatch")
                if ordinal == -1:
                    digest = row["payload"]
                    continue
                record = {"source": json.loads(row["payload"])}
                if kind == "vector_collection":
                    record["vector"] = row["vector"]
                else:
                    source = record["source"]
                    links = [[version, ref] for ref in source.get("sources", [])]
                    if row["item_id"] != source["id"] or sorted(row["links"]) != sorted(links):
                        raise ValueError("Graph dependencies do not match")
                records.append(record)
            if len(page) < _PAGE:
                return {"digest": digest, "rows": records}
            start += _PAGE


def _post_json(connection, path: str, headers: dict, body: dict) -> dict:
    with closing(connection) as client:
        client.request(
            "POST",
            path,
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode(),
            headers=headers,
        )
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError("Index request failed")
            data = response.read(_MAX_RESPONSE + 1)
            if len(data) > _MAX_RESPONSE or response.length:
                raise ValueError("Incomplete index response")
            return json.loads(data)


def checked_embeddings(config: dict, response: dict, count: int) -> list:
    if config.get("model_version") and (
        response.get("model_version") != config["model_version"]
        or response.get("model", config["model"]) != config["model"]
    ):
        raise ValueError("Embedding model revision changed")
    data = sorted(response["data"], key=lambda row: row["index"])
    if "error" in response or [row["index"] for row in data] != list(range(count)):
        raise ValueError("Embedding batch mismatch")
    return [row["embedding"] for row in data]


def probe_embedding(endpoint: str, params: dict, secret: str | None, timeout: float) -> None:
    url = urlsplit(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("Invalid embedding endpoint")
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret.strip()
    response = _post_json(
        connection(url.hostname, url.port, timeout=timeout),
        url.path.rstrip("/") + "/v1/embeddings",
        headers,
        {"model": params["model"], "input": ["health check"], "encoding_format": "float"},
    )
    vector = checked_embeddings(params, response, 1)[0]
    if (
        not isinstance(vector, list)
        or len(vector) != params["dim"]
        or not all(type(v) in (int, float) and abs(v) <= 3.4028234663852886e38 for v in vector)
    ):
        raise ValueError("Invalid embedding")
    fmt = f"<{len(vector)}f"
    if not any(struct.unpack(fmt, struct.pack(fmt, *vector))):
        raise ValueError("Zero embedding")
