"""Regression and performance tests for paginated Zone A snapshot history (Wave B2)."""

from contextlib import contextmanager

from sqlalchemy import event, update
from test_document_snapshots import ZONE, publish_version
from test_document_snapshots import kb as kb

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents import snapshots
from semantica_agent.modules.documents.models import ZoneADocumentVersion, ZoneASnapshotEvent


@contextmanager
def _count_sql(engine):
    queries: list[str] = []

    def before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)


def test_zone_a_snapshots_pagination_and_payload_trimming_no_n_plus_one(kb, monkeypatch):
    client, settings = kb
    for idx in range(25):
        publish_version(client, settings, text=f"第{idx}版")

    # Normal snapshot reads must come from indexed DB columns, not multi-MB disk payloads.
    def _forbid_disk_read(*_args, **_kwargs):
        raise AssertionError("GET /snapshots should not re-read disk snapshot blobs")

    monkeypatch.setattr(snapshots, "read_snapshot", _forbid_disk_read)

    with _count_sql(client.app.state.engine) as queries:
        page1 = client.get(ZONE + "/snapshots")
    assert page1.status_code == 200, page1.text
    d1 = page1.json()["data"]
    assert d1["page"] == 1
    assert d1["page_size"] == 20
    assert d1["total"] == 25
    assert d1["total_pages"] == 2
    assert len(d1["events"]) == 20
    assert [e["event_id"] for e in d1["events"]] == sorted(e["event_id"] for e in d1["events"])
    assert d1["events"][0]["mentions"][0]["normalized_term"] == "有效订单"
    assert len(d1["active_versions"]) == 1
    assert len(queries) <= 10

    with _count_sql(client.app.state.engine) as queries_p2:
        page2 = client.get(ZONE + "/snapshots", params={"page": 2, "page_size": 20})
    assert page2.status_code == 200, page2.text
    d2 = page2.json()["data"]
    assert d2["page"] == 2
    assert d2["page_size"] == 20
    assert d2["total"] == 25
    assert d2["total_pages"] == 2
    assert len(d2["events"]) == 5
    assert d2["events"][0]["event_id"] > d1["events"][-1]["event_id"]
    assert d2["snapshot_ref"] == d1["snapshot_ref"]
    assert d2["active_versions"] == d1["active_versions"]
    assert len(queries_p2) <= 10

    beyond = client.get(ZONE + "/snapshots", params={"page": 9, "page_size": 20})
    assert beyond.status_code == 200
    assert beyond.json()["data"]["events"] == []
    assert beyond.json()["data"]["total"] == 25
    assert beyond.json()["data"]["total_pages"] == 2

    no_mentions = client.get(
        ZONE + "/snapshots", params={"page": 1, "page_size": 20, "include_mentions": False}
    )
    assert no_mentions.status_code == 200
    nm_data = no_mentions.json()["data"]
    assert len(nm_data["events"]) == 20
    assert all(ev["mentions"] == [] for ev in nm_data["events"])
    assert all(ev["parser_version"] and ev["content_sha256"] for ev in nm_data["events"])
    assert len(no_mentions.content) < len(page1.content)

    no_events = client.get(ZONE + "/snapshots", params={"include_events": False})
    assert no_events.status_code == 200
    ne_data = no_events.json()["data"]
    assert ne_data["events"] == []
    assert ne_data["total"] == 25
    assert ne_data["total_pages"] == 2
    assert ne_data["snapshot_ref"] == d1["snapshot_ref"]
    assert ne_data["active_versions"] == d1["active_versions"]

    assert client.get(ZONE + "/snapshots", params={"page": 0}).status_code == 422
    assert client.get(ZONE + "/snapshots", params={"page_size": 101}).status_code == 422


def test_zone_a_snapshots_mismatched_digest_triggers_real_verification_and_error(kb, monkeypatch):
    client, settings = kb
    task = publish_version(client, settings, text="校验回退")

    # Force a DB vs event digest mismatch so the fast DB path is rejected.
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as session:
        session.execute(
            update(ZoneADocumentVersion)
            .where(ZoneADocumentVersion.version_id == task["version_id"])
            .values(snapshot_sha256="f" * 64)
        )

    real_read = snapshots.read_snapshot
    read_calls: list[str] = []

    def spy_read(root, project_id, digest):
        read_calls.append(digest)
        return real_read(root, project_id, digest)

    monkeypatch.setattr(snapshots, "read_snapshot", spy_read)

    # Valid snapshot on disk still resolves via real verified_payload() fallback.
    ok_res = client.get(ZONE + "/snapshots")
    assert ok_res.status_code == 200, ok_res.text
    assert read_calls == [task["candidate_manifest_sha256"]]
    assert ok_res.json()["data"]["events"][0]["mentions"][0]["normalized_term"] == "有效订单"

    # Corrupting the on-disk snapshot payload must fail integrity verification with 404.
    target = (
        settings.resolved_zone_a_snapshot_root / task["candidate_manifest_sha256"] / "payload.json"
    )
    data = target.read_bytes()
    target.unlink()
    target.write_bytes(data[:-1])

    err_res = client.get(ZONE + "/snapshots")
    assert err_res.status_code == 404
    assert err_res.json()["code"] == "DOC_VERSION_NOT_FOUND"


def test_zone_a_snapshots_fallback_cache_deduplicates_shared_snapshot(kb, monkeypatch):
    client, settings = kb
    task = publish_version(client, settings, text="共享缓存")

    # Deprecate twice -> appends a 'withdrawn' event sharing (snapshot_sha256, doc_id, version_id).
    assert (
        client.patch(
            f"{ZONE}/documents/{task['doc_id']}/flags", json={"is_deprecated": True}
        ).status_code
        == 200
    )

    # Force a DB vs event digest mismatch so both 'added' and 'withdrawn' hit the fallback path.
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as session:
        session.execute(
            update(ZoneADocumentVersion)
            .where(ZoneADocumentVersion.version_id == task["version_id"])
            .values(snapshot_sha256="f" * 64)
        )

    real_read = snapshots.read_snapshot
    read_calls: list[str] = []

    def spy_read(root, project_id, digest):
        read_calls.append(digest)
        return real_read(root, project_id, digest)

    monkeypatch.setattr(snapshots, "read_snapshot", spy_read)

    res = client.get(ZONE + "/snapshots", params={"page": 1, "page_size": 10})
    assert res.status_code == 200, res.text
    events = res.json()["data"]["events"]
    assert [e["kind"] for e in events] == ["added", "withdrawn"]
    assert events[0]["mentions"][0]["normalized_term"] == "有效订单"
    assert events[1]["mentions"][0]["normalized_term"] == "有效订单"
    # Both events share (snapshot_sha256, doc_id, version_id) -> read_snapshot called once.
    assert read_calls == [task["candidate_manifest_sha256"]]


def test_zone_a_snapshots_missing_version_row_falls_back_to_real_snapshot(kb, monkeypatch):
    client, settings = kb
    task = publish_version(client, settings, text="缺失版本行")
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as session:
        created_at = session.get(ZoneASnapshotEvent, 1).created_at
        session.add(
            ZoneASnapshotEvent(
                project_id="proj_kb",
                doc_id=task["doc_id"],
                version_id="synthetic_missing_version",
                snapshot_sha256=task["candidate_manifest_sha256"],
                kind="revised",
                created_at=created_at,
            )
        )

    # Mismatched version_id inside payload.json must raise DOC_VERSION_NOT_FOUND.
    res = client.get(ZONE + "/snapshots", params={"page": 1, "page_size": 10})
    assert res.status_code == 404
    assert res.json()["code"] == "DOC_VERSION_NOT_FOUND"


def test_zone_a_snapshots_same_page_mixed_doc_for_same_version_returns_404(kb):
    client, settings = kb
    task = publish_version(client, settings, text="混合事件")
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as session:
        created_at = session.get(ZoneASnapshotEvent, 1).created_at
        session.add(
            ZoneASnapshotEvent(
                project_id="proj_kb",
                doc_id="doc_rogue_same_version",
                version_id=task["version_id"],
                snapshot_sha256=task["candidate_manifest_sha256"],
                kind="revised",
                created_at=created_at,
            )
        )

    res = client.get(
        ZONE + "/snapshots", params={"page": 1, "page_size": 10, "include_mentions": True}
    )
    assert res.status_code == 404
    assert res.json()["code"] == "DOC_VERSION_NOT_FOUND"


def test_zone_a_snapshots_same_page_mixed_digest_for_same_doc_version_returns_404(kb):
    client, settings = kb
    task = publish_version(client, settings, text="混合摘要事件")
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as session:
        created_at = session.get(ZoneASnapshotEvent, 1).created_at
        session.add(
            ZoneASnapshotEvent(
                project_id="proj_kb",
                doc_id=task["doc_id"],
                version_id=task["version_id"],
                snapshot_sha256="f" * 64,
                kind="revised",
                created_at=created_at,
            )
        )

    res = client.get(
        ZONE + "/snapshots", params={"page": 1, "page_size": 10, "include_mentions": True}
    )
    assert res.status_code == 404
    assert res.json()["code"] == "DOC_VERSION_NOT_FOUND"
