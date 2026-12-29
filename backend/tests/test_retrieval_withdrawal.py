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
    assert call(client, pinned, "read_knowledge_doc", zone="A", path=row["file_path"])["isError"]
    outside = int(row["line_range"].split("-L")[1]) + 1
    assert call(
        client, pinned, "read_knowledge_doc", zone="A", path=row["file_path"],
        anchor=row["anchor"], end_line=outside,
    )["isError"]
    assert client.patch(flags, json=dict(is_deprecated=False)).is_success
    assert doc not in recalled(pinned)
    execute(client, submit(client, "full"))
    assert doc in recalled(initialize(client, h))
    assert doc not in recalled(pinned)


def test_withdrawn_non_contiguous_grants_never_expose_gap_lines(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.views import ReleaseView
    from semantica_agent.modules.mcp import evidence

    anchor = "v1:sec-1"
    view = dict(
        policy=dict(project_type="knowledge_only"),
        documents=dict(
            doc1=dict(
                file_path="guide.md",
                version_id="v1",
                snapshot_sha256="s" * 64,
                parser_version=1,
                content_sha256="c" * 64,
            )
        ),
        chunks=[],
    )
    release = ReleaseView(
        "proj_kb",
        "rel_1",
        view,
        None,
        "postgresql",
        "d" * 64,
        0,
        True,
        frozenset({anchor}),
    )
    ctx = SimpleNamespace(
        project_id="proj_kb",
        user_id="u1",
        release_id="rel_1",
        backend="postgresql",
        evidence={
            "c1": dict(
                zone="A",
                doc_id="doc1",
                file_path="guide.md",
                version_id="v1",
                anchor=anchor,
                line_range="L1-L2",
            ),
            "c2": dict(
                zone="A",
                doc_id="doc1",
                file_path="guide.md",
                version_id="v1",
                anchor=anchor,
                line_range="L5-L6",
            ),
        },
    )
    payload = dict(
        parser_version=1,
        content_sha256="c" * 64,
        lines=[dict(section_id="sec-1", text=f"line-{i}") for i in range(1, 7)],
    )
    monkeypatch.setattr(evidence, "read_release", lambda *a, **kw: release)
    monkeypatch.setattr(evidence, "verified_payload", lambda *a, **kw: payload)
    state = SimpleNamespace(engine=None, settings=None)

    class _DummySession:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(evidence, "Session", _DummySession)
    default_text = evidence.read(state, ctx, dict(zone="A", path="guide.md", anchor=anchor))
    assert default_text == "line-1\nline-2\nline-5\nline-6"
    assert "line-3" not in default_text and "line-4" not in default_text
    assert (
        evidence.read(
            state, ctx, dict(zone="A", path="guide.md", anchor=anchor, start_line=1, end_line=2)
        )
        == "line-1\nline-2"
    )
    assert (
        evidence.read(
            state, ctx, dict(zone="A", path="guide.md", anchor=anchor, start_line=5, end_line=6)
        )
        == "line-5\nline-6"
    )
    for bad in (
        dict(start_line=3, end_line=4),
        dict(start_line=1, end_line=6),
        dict(start_line=2, end_line=5),
    ):
        with pytest.raises(AppError) as err:
            evidence.read(state, ctx, dict(zone="A", path="guide.md", anchor=anchor, **bad))
        assert err.value.code == "EVIDENCE_UNAVAILABLE"
