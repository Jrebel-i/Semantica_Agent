"""Direct, non-redirecting embedding and rerank clients."""

import json
import struct
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from semantica_agent.modules.operations.models import InfraService

_MAX_RESPONSE = 64 * 1024 * 1024


class ModelClient:
    def __init__(
        self,
        config: dict,
        services: dict[str, InfraService],
        secrets: dict[str, str],
    ):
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
        auth = "Bearer " + secret
        connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
        headers = {"Content-Type": "application/json", "Authorization": auth}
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
