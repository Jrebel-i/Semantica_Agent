"""Candidate cutoffs must apply after withdrawal even when the version is pinned."""

from datetime import UTC, datetime

import test_pg_store as store
from sqlalchemy.orm import Session

from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.documents.models import ZoneASnapshotEvent
from semantica_agent.modules.retrieval import ranking
from semantica_agent.modules.retrieval.schemas import DebugSearch

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
stores = store.stores


def test_pg_withdrawal_precedes_all_channel_limits(stores, monkeypatch):
    from semantica_agent.modules.builds import indexes
    from semantica_agent.modules.retrieval.postgres import CHANNEL_LIMIT

    pid, owner, reader, builder = stores

    def event(doc, kind):
        with Session(reader) as db, db.begin():
            row = ZoneASnapshotEvent(
                project_id=pid,
                doc_id=doc,
                version_id=doc + "_v",
                kind=kind,
                snapshot_sha256="1" * 64,
                created_at=datetime.now(UTC),
            )
            db.add(row)
            db.flush()
            return row.event_id

    docs = {}
    graph = []
    chunks = []
    for doc, count in (("a", CHANNEL_LIMIT + 1), ("z", 1)):
        version = doc + "_v"
        docs[doc] = dict(event_id=event(doc, "added"), version_id=version)
        ref = version + ":sec"
        graph.append(dict(id=ref, zone="A", kind="section", title="orders", sources=[doc]))
        for i in range(count):
            chunks.append(
                dict(
                    id=f"{ref}:{i}",
                    zone="A",
                    source=ref,
                    doc_id=doc,
                    version_id=version,
                    section_id="sec",
                    start_line=1,
                    end_line=1,
                    text="orders",
                )
            )
    data = store._build(
        stores,
        overlay=dict(chunks=chunks, graph=graph, documents=docs, mentions=[], b_version=None),
    )
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    with Session(reader) as db, db.begin():
        db.add(CurrentRelease(project_id=pid, release_id=data[1]))
    monkeypatch.setattr(indexes, "open_embedder", lambda *args: lambda texts: [[1, 0]])

    def results():
        request = DebugSearch(
            query="orders",
            zones=["A"],
            channels=["exact", "lexical", "vector"],
            release_id=data[1],
            rerank_enabled=False,
        )
        return ranking.search(reader, None, pid, owner, request, permission="ask:chat").hits

    initial = results()
    assert initial and all(hit.ref.startswith("a_v") for hit in initial)
    event("a", "withdrawn")
    hits = results()
    assert [h.ref for h in hits] == ["z_v:sec:0"]
    assert hits[0].ranks == {"lexical": 1, "exact": 1, "vector": 1}
