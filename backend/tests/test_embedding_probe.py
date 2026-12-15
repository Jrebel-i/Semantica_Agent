"""Offline protocol contract for a pinned embedding health probe."""

from semantica_agent.modules.builds import index_http
from semantica_agent.modules.operations.healthcheck import HttpInfraHealthChecker


def test_probe_matches_actual_model_version_and_dimensions(monkeypatch):
    revision = {"model": "sample", "model_version": "v1"}
    response = revision | {"data": [{"index": 0, "embedding": [0, 1]}]}

    def post(connection, path, headers, body):
        assert path == "/api/v1/embeddings" and body["model"] == "sample"
        assert len(body["input"]) == 1 and "private-value" not in str(body)
        assert headers["Authorization"] == "Bearer private-value"
        return response

    def no_network(*args, **kwargs):
        raise AssertionError("GET cannot verify actual embeddings")

    monkeypatch.setattr(index_http, "_post_json", post)
    monkeypatch.setattr("urllib.request.urlopen", no_network)

    def probe():
        return HttpInfraHealthChecker().probe_service(
            service_id="embedding",
            endpoint="https://example.invalid/api",
            params=revision | {"dim": 2, "batch_size": 2},
            secret="private-value",
        )

    assert probe().ok
    for wrong in (
        dict(model_version="v2"),
        dict(model="different"),
        dict(model_version=None),
        dict(data=[{"index": 0, "embedding": [1]}]),
        dict(data=[{"index": 0, "embedding": [0, 0]}]),
        dict(error="private-value"),
    ):
        response.update(wrong)
        check = probe()
        assert not check.ok and "private-value" not in check.message
        response = revision | {"data": [{"index": 0, "embedding": [0, 1]}]}
