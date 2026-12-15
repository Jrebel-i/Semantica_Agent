"""S08 native channel limits, ambiguity and version isolation against a private server."""

import pytest
import test_pg_store as store
from sqlalchemy import text

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.builds.views import ReleaseView
from semantica_agent.modules.retrieval import ranking
from semantica_agent.modules.retrieval.postgres import candidates
from semantica_agent.modules.retrieval.schemas import DebugSearch

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
stores = store.stores


def _view(stores, word, extra_terms=()):
    pid, owner, reader, builder = stores
    graph, chunks = [], []
    for n in range(35):
        # A forbidden zone outnumbers the per-channel limit and sorts first.
        table = n < 32
        ref = "table:air.dw.refund_orders" + str(n) if table else f"concept:air__refund_{n}"
        zone = "B" if table else "C"
        name = "退票张数" + word
        graph.append(
            dict(
                id=ref,
                zone=zone,
                kind="table" if table else "concept",
                sources=[],
                reverse_refs=[],
                name=name,
                payload={"ai_context": {"synonyms": ["退票量"]}},
            )
        )
        chunks.append(
            dict(
                id=ref + ":0",
                source=ref,
                zone=zone,
                table_ref=ref[6:] if table else None,
                text=name + " grossRevenue ADP not_refunded",
            )
        )
    data = store._build(
        stores,
        overlay=dict(
            graph=graph,
            chunks=chunks,
            mentions=[],
            b_version=None,
            dictionary=[word, "退票张数", *extra_terms],
        ),
    )
    job, version, inputs = data
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    return ReleaseView(pid, version, inputs, None, "postgresql", job.input_version)


def test_pg_candidates_filter_before_limit_and_use_the_pinned_vocabulary(stores, monkeypatch):
    from semantica_agent.modules.builds import indexes

    pid, owner, reader, _ = stores
    old = _view(stores, "国内", ["票"])
    other = _view(stores, "国内")
    newer = _view(stores, "国际")
    monkeypatch.setattr(indexes, "open_embedder", lambda *args: lambda texts: [[1, 0]])

    def get(query, zone="C", view=old):
        return candidates(
            reader,
            None,
            view,
            owner,
            "ask:chat",
            query,
            [zone],
            ["lexical", "exact", "vector", "dim_values"],
        )

    assert len(get("票")["lexical"]) == 3
    assert not get("票", view=other)["lexical"]
    assert len(get("退票张数国内")["exact"]) == 3
    assert not get("退票张数国内", view=newer)["exact"]
    assert len(get("退票量")["dim_values"]) == 3
    assert len(get("国内")["vector"]) == 3
    assert len(get("grossRevenue ADP 退票")["lexical"]) == 3
    assert len(get("revenue")["lexical"]) == 3
    assert len(get("退票", "B")["lexical"]) == 25
    assert len(get("refunded", "B")["lexical"]) == 25
    assert list(get("air.dw.refund_orders30", "B")["exact"]) == ["table:air.dw.refund_orders30"]
    assert all(not hits for hits in get("国内", "A").values())
    with pytest.raises(AppError):
        candidates(reader, None, old, "revoked", "ask:chat", "国内", ["C"], ["lexical"])

    def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr(ranking, "rerank", timeout)
    result = ranking.rank(
        reader,
        None,
        old,
        DebugSearch(query="退票量", zones=["C"], channels=["exact"]),
        user_id=owner,
    )
    assert result.degraded and len(result.hits) == 3
    assert all(not hit.sql_eligible for hit in result.hits)


def test_missing_pg_lexical_index_fails_closed(sandbox_pg, stores):
    _, admin, *_ = sandbox_pg
    pid, owner, reader, _ = stores
    old = _view(stores, "故障")
    with admin.begin() as s:
        s.execute(text("DROP INDEX semantica_search.ix_pg_lexical"))
    try:
        with pytest.raises(AppError) as error:
            ranking.search(
                reader,
                None,
                pid,
                owner,
                DebugSearch(query="故障", release_id=old.release_id, channels=["lexical"]),
            )
        assert error.value.status_code == 503
    finally:
        with admin.begin() as s:
            s.execute(
                text(
                    "CREATE INDEX ix_pg_lexical ON "
                    "semantica_search.knowledge_search_cards USING gin (lexical)"
                )
            )


def test_missing_member_is_not_a_knowledge_gap(sandbox_pg, stores):
    _, admin, *_ = sandbox_pg
    pid, owner, reader, _ = stores
    old = _view(stores, "损坏")
    with admin.begin() as s:
        table = "ALTER TABLE semantica_search.knowledge_release_items "
        s.execute(text(table + "NO FORCE ROW LEVEL SECURITY"))
        removed = s.execute(
            text("""
            DELETE FROM semantica_search.knowledge_release_items
             WHERE project_id=:pid AND release_id=:rid AND partition='chunk'
               AND item_id='concept:air__refund_32:0'
        """),
            dict(pid=pid, rid=old.release_id),
        )
        assert removed.rowcount == 1
        s.execute(text(table + "FORCE ROW LEVEL SECURITY"))
    with pytest.raises(AppError) as error:
        ranking.search(
            reader,
            None,
            pid,
            owner,
            DebugSearch(query="损坏", release_id=old.release_id, channels=["lexical"]),
        )
    assert error.value.status_code == 503
