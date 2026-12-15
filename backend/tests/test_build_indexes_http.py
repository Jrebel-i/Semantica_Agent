"""Offline protocol checks for the three platform services."""

from uuid import uuid4

import pytest

from semantica_agent.modules.builds.index_http import RemoteStores
from semantica_agent.modules.builds.indexes import Indexes
from semantica_agent.modules.projects.models import Project


def target(monkeypatch, handler):
    project = Project(neo4j_db="sda_alpha", milvus_collection="sda_alpha_chunks")
    config = {"model": "test", "dim": 2, "batch_size": 8}
    remote = RemoteStores(project, config, {}, {})
    monkeypatch.setattr(remote, "_post", handler)
    return Indexes(remote, config)


def test_batch_embedding_order_and_partial_readback(monkeypatch):
    version = uuid4().hex
    collection = []

    def handler(service, path, body):
        if service == "embedding":
            assert path == "/v1/embeddings" and body["input"] == ["甲", "乙"]
            return {"data": [{"index": 1, "embedding": [1, 2]}, {"index": 0, "embedding": [2, 3]}]}
        assert service == "milvus"
        assert body["collectionName"] == "sda_alpha_chunks"
        if path.endswith("/upsert"):
            collection.extend(body["data"])
            return {"code": 0, "data": {"upsertCount": len(body["data"])}}
        assert path.endswith("/query")
        assert version in body["filter"]
        return {"code": 0, "data": collection[::-1]}

    index = target(monkeypatch, handler)
    rows = [{"id": "a", "text": "甲"}, {"id": "b", "text": "乙"}]
    index.write_vectors(version, rows)
    assert {item["ordinal"]: item["vector"] for item in collection if item["ordinal"] >= 0} == {
        0: [2, 3],
        1: [1, 2],
    }
    assert index.read_vectors(version) == rows
    collection[:] = [row for row in collection if row["ordinal"] != 1]
    with pytest.raises(ValueError):
        index.read_vectors(version)


def test_graph_scoped_and_errors_fatal(monkeypatch):
    version = uuid4().hex
    nodes = []
    links = []

    def handler(service, path, body):
        assert service == "neo4j" and path == "/db/sda_alpha/tx/commit"
        (statement,) = body["statements"]
        params = statement["parameters"]
        if "rows" in params:
            nodes.extend(params["rows"])
            data = []
        elif "edges" in params:
            assert params["version"] == version
            links.extend(params["edges"])
            data = []
        else:
            assert params["version"] == version
            data = []
            for node in nodes:
                sources = [[version, dst] for src, dst in links if src == node.get("item_id")]
                data.append({"row": [{**node, "links": sources}]})
        return {"errors": [], "results": [{"data": data}]}

    index = target(monkeypatch, handler)
    rows = [{"id": "a", "name": "甲"}, {"id": "b", "sources": ["a"]}]
    index.write_graph(version, rows)
    assert index.read_graph(version) == rows
    assert links == [("b", "a")]
    links.clear()
    with pytest.raises(ValueError):
        index.read_graph(version)
    failed = target(monkeypatch, lambda *_: {"errors": [{"message": "error"}], "results": []})
    with pytest.raises(ValueError):
        failed.write_graph(version, rows)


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
    def handler(service, *_):
        assert service == "embedding"
        return {"data": data}

    with pytest.raises(ValueError):
        target(monkeypatch, handler).write_vectors(uuid4().hex, [{"id": "x", "text": "甲"}])
