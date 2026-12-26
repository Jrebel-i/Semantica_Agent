from itertools import permutations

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
        [{"index": False, "embedding": [1, 2]}],
        [{"index": 0.0, "embedding": [1, 2]}],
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


def test_embedding_accepts_only_permutations_of_integer_positions(monkeypatch):
    client = ModelClient({"model": "test"}, {}, {})
    texts = ["a", "b", "c"]
    expected = [[i, 1] for i in range(len(texts))]
    rows = []
    monkeypatch.setattr(client, "_post", lambda *args: {"data": rows})
    for order in permutations(range(len(texts))):
        rows = [dict(index=i, embedding=expected[i]) for i in order]
        assert client.embed(texts) == expected
        for row in rows:
            i = row["index"]
            for invalid in (bool(i), float(i), str(i), -1, len(texts), None, (i + 1) % len(texts)):
                row["index"] = invalid
                with pytest.raises(ValueError):
                    client.embed(texts)
            row["index"] = i
