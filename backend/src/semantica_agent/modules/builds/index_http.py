"""Direct, non-redirecting embedding and rerank clients."""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from threading import TIMEOUT_MAX
from urllib.parse import urlsplit

from semantica_agent.modules.operations.models import InfraService

_MAX_RESPONSE = 64 * 1024 * 1024


class TransientIndexError(ValueError):
    """A retryable transport or service failure. Invalid embedding data is permanent."""


def _endpoint(endpoint, kind):
    url = urlsplit(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError(f"Invalid {kind} endpoint")
    return url, HTTPSConnection if url.scheme == "https" else HTTPConnection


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
        url, connection = _endpoint(self.services[service].endpoint, "index")
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self._secrets[service],
        }
        timeout = 20
        if service == "rerank":
            raw_params = self.services[service].params_json
            params = {} if raw_params is None else json.loads(raw_params)
            if not isinstance(params, dict):
                raise ValueError("Invalid rerank configuration")
            timeout = params.get("timeout_seconds", 2.0)
            if type(timeout) not in (int, float) or not 0 < timeout <= TIMEOUT_MAX:
                raise ValueError("Invalid rerank timeout")
        try:
            return _post_json(
                connection(url.hostname, url.port, timeout=timeout),
                url.path.rstrip("/") + path,
                headers,
                body,
            )
        except TransientIndexError:
            raise
        except (TimeoutError, ConnectionError, HTTPException):
            raise TransientIndexError("Index service unavailable") from None
        except (OSError, ValueError):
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
            if response.status in (408, 429, 500, 502, 503, 504):
                raise TransientIndexError("Index service unavailable")
            if response.status != 200:
                raise ValueError("Index request failed")
            data = response.read(_MAX_RESPONSE + 1)
            if len(data) > _MAX_RESPONSE or response.length:
                raise ValueError("Incomplete index response")
            return json.loads(data)


def indexed_values(rows: object, count: int, field: str, error: str) -> list:
    """Return a complete batch in request order. JSON true and 1.0 are not positions."""
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(error)
    ordered = [None] * count
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(error)
        index, value = row.get("index"), row.get(field)
        if type(index) is not int or not 0 <= index < count:
            raise ValueError(error)
        if value is None or ordered[index] is not None:
            raise ValueError(error)
        ordered[index] = value
    return ordered


def checked_embeddings(config: dict, response: dict, count: int) -> list:
    if not isinstance(response, dict):
        raise ValueError("Embedding batch mismatch")
    if config.get("model_version") and (
        response.get("model_version") != config["model_version"]
        or response.get("model", config["model"]) != config["model"]
    ):
        raise ValueError("Embedding model revision changed")
    if "error" in response:
        raise ValueError("Embedding batch mismatch")
    return indexed_values(response.get("data"), count, "embedding", "Embedding batch mismatch")


def probe_embedding(endpoint: str, params: dict, secret: str | None, timeout: float) -> None:
    url, connection = _endpoint(endpoint, "embedding")
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret.strip()
    response = _post_json(
        connection(url.hostname, url.port, timeout=timeout),
        url.path.rstrip("/") + "/v1/embeddings",
        headers,
        {"model": params["model"], "input": ["health check"], "encoding_format": "float"},
    )
    checked_vector_peak(checked_embeddings(params, response, 1)[0], params["dim"])


def checked_vector_peak(vector, dim, *, zero_error="Zero embedding") -> float:
    """Validate float32 components and return their largest absolute value."""
    if not isinstance(vector, list) or len(vector) != dim:
        raise ValueError("Invalid embedding")
    peak = 0.0
    for v in vector:
        if type(v) not in (int, float) or not (magnitude := abs(v)) <= 3.4028234663852886e38:
            raise ValueError("Invalid embedding")
        if magnitude > peak:
            peak = magnitude
    # Half of the smallest float32 subnormal rounds to even (zero).
    if peak <= 2.0**-150:
        raise ValueError(zero_error)
    return peak
