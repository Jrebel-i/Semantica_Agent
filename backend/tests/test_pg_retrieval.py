"""S08 native channel limits, ambiguity and version isolation against a private server."""

import json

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


@pytest.fixture(autouse=True)
def _isolate_vector_threshold(monkeypatch):
    monkeypatch.delenv("SEMANTICA_VECTOR_MIN_SIMILARITY", raising=False)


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
    old = _view(stores, "国内", ["票", "退票量"])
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
    calls = []

    def embed(texts):
        calls.append(texts)
        return [[1, 0]]

    monkeypatch.setattr(indexes, "open_embedder", lambda *args: embed)
    combined = candidates(
        reader,
        None,
        old,
        owner,
        "ask:chat",
        "统计退票量",
        ["C", "B"],
        ["exact", "dim_values", "vector"],
    )
    assert len(combined["vector"]) == 28
    assert len(combined["exact"]) == 28
    assert len(combined["dim_values"]) == 3
    assert calls == [["统计退票量"]]
    with monkeypatch.context() as patch:
        patch.setenv("SEMANTICA_VECTOR_MIN_SIMILARITY", "0.5")
        patch.setattr(indexes, "open_embedder", lambda *args: lambda texts: [[0, 1]])
        filtered = get("退票量")
        assert not filtered["vector"] and len(filtered["exact"]) == 3
    assert len(get("国内")["vector"]) == 3
    assert len(get("grossRevenue ADP 退票")["lexical"]) == 3
    assert len(get("revenue")["lexical"]) == 3
    assert len(get("退票", "B")["lexical"]) == 25
    assert len(get("refunded", "B")["lexical"]) == 25
    assert list(get("air.dw.refund_orders30", "B")["exact"]) == ["table:air.dw.refund_orders30"]
    assert all(not hits for hits in get("国内", "A").values())
    for release in (old, newer, other, old):
        for zones in (["B"], ["C"], ["B", "C"], ["A"], ["C", "B"]):
            request = DebugSearch(
                query="退票张数国内",
                zones=zones,
                channels=["exact"],
                top_k=20,
                rerank_enabled=False,
            )
            result = ranking.rank(reader, None, release, request, user_id=owner)
            expected = sorted(
                n["id"]
                for n in release.manifest["graph"]
                if n["zone"] in zones and n["name"] == request.query
            )
            assert result.release_id == release.release_id
            assert [h.ref for h in result.hits] == expected[: request.top_k]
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


def test_legacy_restored_metric_is_searchable_without_published_chunks(stores):
    from semantica_agent.modules.builds.release_projection import project_release

    pid, owner, reader, builder = stores
    ref = "metric:air__refund"
    old = "metric:air__old_refund"
    item = dict(
        file_path="air.yaml",
        sources=[],
        sql_eligible=False,
        payload=dict(display_name="退票张数", expression=dict(sql="sum(refunds)")),
    )
    data = store._build(
        stores,
        overlay=dict(
            build_contract_version="s17.5",
            evidence={ref: item, old: item},
            quarantine={ref: ["缺少粒度证明"], old: ["已废弃：口径变更"]},
            dictionary=["退票张数"],
        ),
    )
    job, version, inputs = data
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    release = ReleaseView(
        pid,
        version,
        project_release(inputs),
        None,
        "postgresql",
        job.input_version,
        member_count=len(inputs["graph"]) + len(inputs["chunks"]),
    )
    request = DebugSearch(
        query="退票张数", zones=["C"], channels=["exact", "lexical"], rerank_enabled=False
    )
    (hit,) = ranking.rank(reader, None, release, request, user_id=owner).hits
    assert hit.ref == ref and hit.sql_eligible and not hit.reasons
    assert hit.source_path == "c_zone/air.yaml" and "sum(refunds)" in hit.snippet
    assert set(hit.scores) == {"exact", "lexical"}


def test_pg_sentence_terms_keep_identifier_boundaries(stores):
    pid, owner, reader, builder = stores
    graph = [
        dict(
            id=f"concept:{i}",
            name=f"实体{i}",
            kind="concept",
            zone="C",
            sources=[],
            reverse_refs=[],
            payload={"ai_context": {"synonyms": [alias]}},
        )
        for i, alias in enumerate(["安卓端", "国航", "GMV", "GMV2"])
    ]
    chunks = [dict(id=n["id"] + ":0", source=n["id"], zone="C", text=n["name"]) for n in graph]
    index_cfg = dict(
        backend="postgresql",
        model="sample",
        model_version="1",
        dim=2,
        preprocessing_version="v1",
        batch_size=2,
        services={},
        tokenizer_version="mixed-v3",
        card_version="v1",
    )
    data = store._build(
        stores,
        overlay=dict(
            graph=graph,
            chunks=chunks,
            mentions=[],
            dictionary=["安卓端", "GMV"],
            index_config=index_cfg,
        ),
    )
    job, version, inputs = data
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    release = ReleaseView(pid, version, inputs, None, "postgresql", job.input_version)
    request = DebugSearch(
        query="统计安卓端国航GMV2",
        channels=["exact", "lexical", "dim_values", "c_graph"],
        zones=["C"],
        rerank_enabled=False,
    )
    result = ranking.rank(reader, None, release, request, user_id=owner)
    assert "concept:2" not in {h.ref for h in result.hits}
    assert {h.ref: set(h.scores) for h in result.hits} == {
        "concept:0": set(request.channels),
        "concept:1": {"lexical", "dim_values", "c_graph"},
        "concept:3": set(request.channels),
    }
    # Reverse direction: querying GMV must never hit GMV2 on any channel including lexical.
    reverse = ranking.rank(
        reader,
        None,
        release,
        DebugSearch(
            query="统计GMV",
            channels=["exact", "lexical", "dim_values", "c_graph"],
            zones=["C"],
            rerank_enabled=False,
        ),
        user_id=owner,
    )
    assert {h.ref for h in reverse.hits} == {"concept:2"}


def test_signed_and_hyphenated_dimension_codes_keep_sign_and_boundaries(sandbox_pg, stores):
    pid, owner, reader, builder = stores
    graph = [
        dict(
            id=f"binding:{key}",
            zone="C",
            kind="binding",
            name=name,
            sql_eligible=True,
            sources=[],
            reverse_refs=[],
            payload=dict(
                display_name=name,
                concept_ref="",
                field="flag_code",
                filter_predicate=f"flag_code = '{code}'",
                ai_context={"synonyms": [code]},
            ),
        )
        for key, name, code in (
            ("neg", "负值项", "-1"),
            ("plus", "正号项", "+1"),
            ("pos", "常规项", "1"),
            ("grade_a", "甲级项", "A"),
            ("grade_ap1", "甲加项", "A+1"),
            ("ord", "单号项", "ORD-2026-01"),
        )
    ]
    chunks = [dict(id=n["id"] + ":0", source=n["id"], zone="C", text=n["name"]) for n in graph]
    index_cfg = dict(
        backend="postgresql",
        model="sample",
        model_version="1",
        dim=2,
        preprocessing_version="v1",
        batch_size=2,
        services={},
        tokenizer_version="mixed-v3",
        card_version="v1",
    )
    data = store._build(
        stores,
        overlay=dict(
            policy=dict(project_type="warehouse"),
            graph=graph,
            chunks=chunks,
            mentions=[],
            dictionary=["-1", "+1", "1", "A", "A+1"],
            index_config=index_cfg,
        ),
    )
    job, version, inputs = data
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    release = ReleaseView(pid, version, inputs, None, "postgresql", job.input_version)
    for query, expected_refs, check_lexical in (
        ("-1", {"binding:neg"}, True),
        ("状态为-1", {"binding:neg"}, True),
        ("+1", {"binding:plus"}, False),
        ("状态为+1", {"binding:plus"}, False),
        ("状态为1", {"binding:pos"}, True),
        ("A", {"binding:grade_a"}, False),
        ("A+1", {"binding:grade_ap1"}, True),
        ("状态为A+1", {"binding:grade_ap1"}, True),
        ("查询ORD-2026-01", {"binding:ord"}, True),
    ):
        channels = ("exact", "dim_values", "lexical") if check_lexical else ("exact", "dim_values")
        for channel in channels:
            req = DebugSearch(
                query=query,
                channels=[channel],
                zones=["C"],
                rerank_enabled=False,
            )
            assert {
                h.ref for h in ranking.rank(reader, None, release, req, user_id=owner).hits
            } == expected_refs


def _assert_unavailable(client, stores, release, channels):
    pid, owner, reader, _ = stores
    request = DebugSearch(
        query="退票量", release_id=release.release_id, channels=channels, rerank_enabled=False
    )
    with pytest.raises(AppError) as error:
        ranking.search(reader, None, pid, owner, request)
    assert (error.value.status_code, error.value.code) == (503, "RETRIEVAL_UNAVAILABLE")
    response = client.post(f"/api/v1/retrieval/{pid}/debug-search", json=request.model_dump())
    assert response.status_code == 503 and response.json()["code"] == error.value.code
    assert not response.json().get("data")


def test_invalid_pg_query_vectors_never_publish_partial_results(sandbox_pg, stores, monkeypatch):
    from semantica_agent.modules.builds import indexes

    monkeypatch.delenv("SEMANTICA_VECTOR_MIN_SIMILARITY", raising=False)
    client, *_ = sandbox_pg
    pid, owner, reader, _ = stores
    release = _view(stores, "向量")
    batch = []
    monkeypatch.setattr(indexes, "open_embedder", lambda *args: lambda texts: batch)
    for vector in ([10**400, 1], [True, 1], [1, 1e50], [0, 1e-50], [0, 0], [1], [1, 0, 0]):
        batch[:] = [vector]
        with pytest.raises(ValueError):
            candidates(reader, None, release, owner, "ask:chat", "退票量", ["C"], ["vector"])
        for channels in (["vector"], ["exact", "vector"]):
            _assert_unavailable(client, stores, release, channels)
    request = DebugSearch(
        query="退票量",
        release_id=release.release_id,
        channels=["vector"],
        zones=["C"],
        rerank_enabled=False,
    )
    for scale in (1, 1e-40, 1e-30, 1e20, 3.4028234663852886e38):
        for x, y, expected in ((1, 0, 1), (0, 1, 0), (-1, 0, -1), (1, 1, 2**-0.5)):
            batch[:] = [[x * scale, y * scale]]
            hits = ranking.search(reader, None, pid, owner, request).hits
            assert len(hits) == 3
            assert all(hit.scores["vector"] == pytest.approx(expected) for hit in hits)


def test_nonfinite_stored_cosine_cannot_escape_as_a_search_hit(sandbox_pg, stores, monkeypatch):
    from semantica_agent.modules.builds import indexes

    client, *_ = sandbox_pg
    pid, owner, reader, builder = stores
    job, version, inputs = store._build(stores)
    # This stored vector is nonzero, but squaring its first component underflows.
    write_candidate(builder, job, version, inputs, lambda texts: [[1e-30, 0] for _ in texts])
    store._publish(stores, job, version, inputs)
    release = ReleaseView(pid, version, inputs, None, "postgresql", job.input_version)
    for sign in (-1, 1):
        monkeypatch.setattr(indexes, "open_embedder", lambda *a, s=sign: lambda texts: [[0, s]])
        with pytest.raises(ValueError, match="Invalid retrieval score"):
            candidates(reader, None, release, owner, "ask:chat", "退票量", ["C"], ["vector"])
        _assert_unavailable(client, stores, release, ["vector", "exact"])


def test_missing_pg_lexical_index_fails_closed(sandbox_pg, stores):
    client, admin, *_ = sandbox_pg
    pid, owner, reader, _ = stores
    old = _view(stores, "故障")
    create = "CREATE INDEX ix_pg_lexical ON semantica_search.knowledge_search_cards "
    drop = "DROP INDEX IF EXISTS semantica_search.ix_pg_lexical"
    # A matching name on an unrelated column, partial index or different access
    # method cannot provide the required full-release GIN projection.
    try:
        for definition in (
            "",
            "USING gin (aliases)",
            "USING gin (lexical) WHERE false",
            "(lexical)",
        ):
            with admin.begin() as s:
                s.exec_driver_sql(drop)
                if definition:
                    s.exec_driver_sql(create + definition)
            for channels in (["lexical"], ["exact", "lexical", "dim_values"]):
                _assert_unavailable(client, stores, old, channels)
            exact = DebugSearch(query="退票张数故障", release_id=old.release_id, channels=["exact"])
            assert ranking.search(reader, None, pid, owner, exact).hits
    finally:
        with admin.begin() as s:
            s.exec_driver_sql(drop)
            s.exec_driver_sql(create + "USING gin (lexical)")
    assert ranking.search(
        reader,
        None,
        pid,
        owner,
        DebugSearch(query="故障", release_id=old.release_id, channels=["lexical"]),
    ).hits


def test_missing_member_is_not_a_knowledge_gap(sandbox_pg, stores):
    client, admin, *_ = sandbox_pg
    pid, owner, reader, _ = stores
    good = _view(stores, "保留")
    for partition, suffix in (("chunk", ":0"), ("graph", "")):
        old = _view(stores, "损坏" + partition)
        with admin.begin() as s:
            table = "ALTER TABLE semantica_search.knowledge_release_items "
            s.exec_driver_sql(table + "NO FORCE ROW LEVEL SECURITY")
            removed = s.execute(
                text("""
                DELETE FROM semantica_search.knowledge_release_items
                 WHERE project_id=:pid AND release_id=:rid AND partition=:part AND item_id=:item
                """),
                dict(
                    pid=pid,
                    rid=old.release_id,
                    part=partition,
                    item="concept:air__refund_32" + suffix,
                ),
            )
            assert removed.rowcount == 1
            s.exec_driver_sql(table + "FORCE ROW LEVEL SECURITY")
        for channels in (["lexical"], ["exact"], ["c_graph"], ["dim_values", "exact"]):
            _assert_unavailable(client, stores, old, channels)
        request = DebugSearch(
            query="退票张数保留", zones=["C"], release_id=good.release_id, channels=["exact"]
        )
        assert len(ranking.search(reader, None, pid, owner, request).hits) == 3


def test_manifest_and_candidate_digests_cannot_be_mixed_between_releases(sandbox_pg, stores):
    client, admin, *_ = sandbox_pg
    from semantica_agent.modules.builds.policy import digest

    pid = stores[0]
    releases = [_view(stores, word) for word in ("国内", "国际")]
    for original, other in (releases, releases[::-1]):
        # Keep the build row internally valid and unique, but mix vocabulary
        # from another release into the manifest sealed for this candidate.
        mixed = dict(original.manifest, dictionary=other.manifest["dictionary"])
        raw = json.dumps(mixed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with admin.begin() as db:
            changed = db.execute(
                text(
                    "UPDATE knowledge_builds SET manifest=:manifest, published_digest=:digest "
                    "WHERE project_id=:pid AND release_id=:rid"
                ),
                dict(pid=pid, rid=original.release_id, digest=digest(raw), manifest=raw),
            )
            assert changed.rowcount == 1
        _assert_unavailable(client, stores, original, ["exact", "lexical"])
