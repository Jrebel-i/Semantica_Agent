"""Personal model discovery using the approved LiteLLM gateway."""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from semantica_agent.modules.operations.probing import scrub_secrets_from_text
from semantica_agent.modules.operations.runners import MODEL_ID_RE

_MAX_CATALOG_BYTES = 1024 * 1024


class ModelGatewayError(Exception):
    """The personal model catalog could not be retrieved in full."""


def model_protocols(model_id: str) -> list[str]:
    """pi supports both tagged protocols. Untagged models are shared."""
    protocols = ["pi_rpc"]
    if not model_id.endswith("#codex"):
        protocols.append("anthropic_claude")
    if not model_id.endswith("#claude"):
        protocols.append("openai_codex")
    return protocols


def _fetch_catalog(base_url: str, api_key: str) -> bytes:
    url = urlsplit(base_url)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not api_key
        or not api_key.isascii()
        or not api_key.isprintable()
        or " " in api_key
    ):
        raise ModelGatewayError()

    # A single direct request keeps the personal key off redirects and ambient proxies.
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    with closing(connection(url.hostname, url.port, timeout=8)) as client:
        client.request(
            "GET",
            f"{url.path.rstrip('/')}/models",
            headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        with client.getresponse() as response:
            if response.status != 200:
                raise ModelGatewayError()
            expected = response.getheader("Content-Length")
            body = response.read(_MAX_CATALOG_BYTES + 1)
            if len(body) > _MAX_CATALOG_BYTES or (
                expected is not None and int(expected) != len(body)
            ):
                raise ModelGatewayError()
            return body


class ModelGateway:
    def list_models(self, *, base_url: str, api_key: str) -> dict[str, list[str]]:
        try:
            catalog = json.loads(_fetch_catalog(base_url, api_key).decode("utf-8"))
        except (OSError, HTTPException, ValueError, RecursionError):
            raise ModelGatewayError() from None

        if (
            not isinstance(catalog, dict)
            or not isinstance(catalog.get("data"), list)
            or "error" in catalog
            or catalog.get("has_more", False) is not False
        ):
            raise ModelGatewayError()

        models = {}
        for item in catalog["data"]:
            model_id = item.get("id") if isinstance(item, dict) else None
            if (
                not isinstance(model_id, str)
                or not MODEL_ID_RE.fullmatch(model_id)
                or scrub_secrets_from_text(model_id, api_key) != model_id
            ):
                raise ModelGatewayError()
            models[model_id] = model_protocols(model_id)
        return models
