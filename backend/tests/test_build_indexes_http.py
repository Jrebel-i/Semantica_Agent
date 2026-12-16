import pytest

from semantica_agent.modules.builds.index_http import ModelClient, probe_embedding


def test_batch_embedding_order(monkeypatch):
    client = ModelClient({"model": "test"}, {}, {})

    def response(service, path, body):
        assert (service, path, body["input"]) == ("embedding", "/v1/embeddings", ["a", "b"])
        return {"data": [{"index": 1, "embedding": [1, 2]}, {"index": 0, "embedding": [3, 4]}]}

    monkeypatch.setattr(client, "_post", response)
    assert client.embed(["a", "b"]) == [[3, 4], [1, 2]]


@pytest.mark.parametrize(
    "data",
    [
        [],
        [{"index": 1, "embedding": [1, 2]}],
        [{"index": 0, "embedding": [1]}],
        [{"index": 0, "embedding": [0, 0]}],
        [{"index": 0, "embedding": [1e50, 0]}],
        [{"index": 0, "embedding": [1e-50, 0]}],
    ],
)
def test_invalid_embeddings_block_write(monkeypatch, data):
    from semantica_agent.modules.builds import index_http

    monkeypatch.setattr(index_http, "_post_json", lambda *_: {"data": data})
    with pytest.raises(ValueError):
        probe_embedding("https://model.invalid", dict(dim=2, model="test"), None, 1)
