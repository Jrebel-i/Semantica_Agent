from itertools import product

import pytest
from pydantic import ValidationError
from test_document_snapshots import kb as kb

from semantica_agent.modules.builds.schemas import BuildInput
from semantica_agent.modules.retrieval.schemas import DebugSearch


def _rejected(client, url, schema, body, *location):
    with pytest.raises(ValidationError) as error:
        schema(**body)
    assert error.value.errors()[0]["loc"] == location
    response = client.post(url, json=body)
    assert response.status_code == 422 and response.json()["code"] == "VALIDATION_ERROR"
    assert [item["loc"] for item in response.json()["data"]["errors"]] == [
        ["body", *map(str, location)]
    ]


def test_no_shadow_promotion(kb):
    """#108/#109. A retired cutover flag must never silently select another release."""
    from test_build_incremental import URL, submit

    client, _ = kb

    def state():
        response = client.get(URL)
        assert response.status_code == 200, response.text
        page = response.json()["data"]
        return page["total"], page["active_job_id"], page["current"]

    assert state() == (0, None, None)
    for mode, value in product(("full", "incremental"), (None, False, "", "a" * 32)):
        body = dict(mode=mode, trigger_reason="release")
        BuildInput(**body)
        body["promote_shadow_release"] = value
        _rejected(client, URL, BuildInput, body, "promote_shadow_release")
    assert state() == (0, None, None)
    job = submit(client, "full")
    assert state() == (1, job, None)


def test_debug_has_no_backend_selector(kb):
    from test_build_incremental import execute, submit
    from test_retrieval import API, search

    client, _ = kb
    execute(client, submit(client, "full"))
    for channel in ("exact", "lexical", "vector", "c_graph", "dim_values"):
        base = dict(query="orders", channels=[channel])
        DebugSearch(**base)
        assert search(client, **base)["channels"] == [channel]
        for backend in (None, "legacy", "postgresql"):
            _rejected(client, API, DebugSearch, dict(**base, backend=backend), "backend")
        for alias in ("neo4j_bm25", "milvus_vector"):
            for channels in ([alias], [channel, alias], [alias, channel]):
                body = dict(query="orders", channels=channels)
                _rejected(client, API, DebugSearch, body, "channels", channels.index(alias))


def test_sqlite_fixture_does_not_block_embedding_changes(kb):
    from sqlalchemy.orm import Session
    from test_build_incremental import execute, submit
    from test_document_snapshots import publish_version

    from semantica_agent.modules.operations.search import embedding_error, search_backends

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    with Session(client.app.state.engine) as session:
        profile = next(p for p in search_backends(session) if p.project_id == "proj_kb")
        assert profile.release_id and not profile.error
        assert not profile.requires_rebuild and not profile.required_services
        params = dict(model="fixture", model_version="v1", dim=3, batch_size=4)
        assert embedding_error(session, params, enabled=True) is None
