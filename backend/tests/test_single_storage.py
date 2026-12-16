import pytest
from pydantic import ValidationError
from test_document_snapshots import kb as kb

from semantica_agent.modules.builds.schemas import BuildInput
from semantica_agent.modules.retrieval.schemas import DebugSearch


def test_no_shadow_promotion():
    with pytest.raises(ValidationError):
        BuildInput(mode="full", trigger_reason="release", promote_shadow_release="a" * 32)


@pytest.mark.parametrize(
    "overrides",
    [
        {"backend": "legacy"},
        {"backend": "postgresql"},
        {"channels": ["neo4j_bm25"]},
        {"channels": ["milvus_vector"]},
    ],
)
def test_debug_has_no_backend_selector(overrides):
    with pytest.raises(ValidationError):
        DebugSearch(**({"query": "orders", "channels": ["vector"]} | overrides))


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
