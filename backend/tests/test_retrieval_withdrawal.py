"""An issued anchor is readable even when a pinned search loses its source."""

from test_build_incremental import URL, execute, submit
from test_document_snapshots import ZONE, confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_project_mcp import account, call, initialize
from test_retrieval import search


def test_withdrawal_fences_pinned_search_and_rollback_until_new_publication(kb):
    from semantica_agent.modules.builds.views import read_for_search
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session

    client, settings = kb
    first = publish_version(client, settings)
    other = confirm(client, settings, stage(client, "保留材料", filename="other.md"))
    execute(client, submit(client, "full"))
    original = search(client)["release_id"]
    h, _ = account(client)
    pinned = initialize(client, h)

    def recalled(session):
        result = call(client, session, query="有效订单", zones=["A"])
        return {r["doc_id"]: r for r in result["structuredContent"]["a_zone_chunks"]}

    doc = first["doc_id"]
    row = recalled(pinned)[doc]
    flags = f"{ZONE}/documents/{doc}/flags"
    assert client.patch(flags, json=dict(is_deprecated=True)).is_success
    assert set(recalled(pinned)) == {other["doc_id"]}
    assert not search(client, release_id=original)["hits"]
    engine = client.app.state.engine
    actor = resolve_authenticated_session(
        engine, settings, client.headers["Authorization"].split()[1]
    )
    view = read_for_search(
        engine, settings, "proj_kb", actor.user.user_id, original, permission="ask:chat"
    )
    assert {m["doc_id"] for m in view.manifest["mentions"]} == {other["doc_id"]}
    assert set(view.vectors) == {chunk["id"] for chunk in view.manifest["chunks"]}
    execute(client, submit(client, "full"))
    newer = search(client)["release_id"]
    path = URL.removesuffix("/jobs") + f"/snapshots/{original}/rollback"
    rollback = client.post(path, json=dict(expected_release_id=newer))
    assert rollback.is_success, rollback.text
    fresh = initialize(client, h)
    assert set(recalled(fresh)) == {other["doc_id"]}
    assert set(recalled(pinned)) == {other["doc_id"]}

    def read(session):
        return call(
            client,
            session,
            "read_knowledge_doc",
            zone="A",
            path=row["file_path"],
            anchor=row["anchor"],
        )

    assert "初版" in str(read(pinned))
    assert read(fresh)["isError"]
    assert client.patch(flags, json=dict(is_deprecated=False)).is_success
    assert doc not in recalled(pinned)
    execute(client, submit(client, "full"))
    assert doc in recalled(initialize(client, h))
    assert doc not in recalled(pinned)
