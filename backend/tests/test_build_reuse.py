"""A complete candidate may reuse only exact chunks from an intact pinned release."""

from uuid import uuid4

import pytest
from test_build_indexes import provision

from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.builds.indexes import index_config, open_indexes
from semantica_agent.modules.builds.sources import _chunks


@pytest.fixture
def indexes(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        args = settings, engine, provision(engine, "alpha")
        yield open_indexes(*args, index_config(*args))
    finally:
        engine.dispose()


def chunks(**items):
    view = {"chunks": []}
    for name, text in items.items():
        _chunks(view, name, "C", text)
    return view["chunks"]


def vectors(indexes, version):
    return indexes.stores.get("vectors", version)["rows"]


def test_matches_full_in_candidate_order_without_embedding_unchanged(indexes, monkeypatch):
    base, candidate, full, empty = (uuid4().hex for _ in range(4))
    previous = chunks(a="出票", b="退票", c="已撤回", d="净出票量")
    current = chunks(d="净出票量", b="退票率", a="出票", e="已撤回")
    indexes.write_vectors(base, previous)
    indexes.write_vectors(full, current)
    embedded = []
    embed = indexes.stores.embed

    def track(texts):
        embedded.extend(texts)
        return embed(texts)

    monkeypatch.setattr(indexes.stores, "embed", track)
    reused = indexes.write_incremental(candidate, current, base)
    assert embedded == ["退票率", "已撤回"]
    assert reused == 2
    assert indexes.read_vectors(candidate) == current
    assert vectors(indexes, candidate) == vectors(indexes, full)
    assert indexes.write_incremental(empty, [], candidate) == 0
    assert indexes.read_vectors(empty) == []
    assert indexes.read_vectors(base) == previous
    assert indexes.read_vectors(candidate) == current


@pytest.mark.parametrize("fault", ["corruption", "missing", "model", "overwrite"])
def test_invalid_base_cannot_seed_a_new_index(indexes, fault):
    base, candidate = uuid4().hex, uuid4().hex
    previous = chunks(a="出票")
    if fault != "missing":
        indexes.write_vectors(base, previous)
    if fault == "corruption":
        payload = indexes.stores.get("vectors", base)
        payload["rows"][0]["vector"][0] += 1
        import json

        from sqlalchemy import text

        with indexes.stores.engine.begin() as db:
            db.execute(
                text("UPDATE fixture_indexes SET payload=:data WHERE version=:v"),
                dict(data=json.dumps(payload), v=base),
            )
    if fault == "model":
        indexes.config["model"] = "different"
    with pytest.raises(ValueError):
        indexes.write_incremental(base if fault == "overwrite" else candidate, [], base)
    with pytest.raises(ValueError):
        indexes.read_vectors(candidate)
    if fault == "overwrite":
        assert indexes.read_vectors(base) == previous
