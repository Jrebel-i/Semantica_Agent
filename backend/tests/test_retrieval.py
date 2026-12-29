"""Release-bound debug search through the real HTTP, publication and authorization paths."""

import pytest
from test_build_incremental import URL, execute, submit
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

API = "/api/v1/retrieval/proj_kb/debug-search"
PARAMS = dict(query="初版", channels=["lexical"], rerank_enabled=False)


def search(client, url=API, **options):
    response = client.post(url, json={**PARAMS, **options})
    assert response.is_success, response.text
    return response.json()["data"]


def test_supplements_only_scoped_terms_and_pins_evidence(kb):
    from test_document_migration import _FakeDualModelClient

    client, settings = kb
    publish_version(client, settings)
    for name in ("补充", "例外"):
        confirm(client, settings, stage(client, name, filename=f"{name}.md"))

    class Hotel(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            data = super().generate_structured_candidates(**kwargs)
            data["mentions"][0]["business_domain"] = "酒店"
            return data

    client.app.state.zone_a_migration_client = Hotel()
    confirm(client, settings, stage(client, "同名异义", filename="hotel.md"))
    execute(client, submit(client, "full"))
    result = search(client)
    hits = result["hits"]
    assert len(hits) == 3 and [h["supplemental"] for h in hits] == [False, True, True]
    assert "同名异义" not in str(result)
    assert all(
        any("运营订单" in path and hits[0]["ref"] in path for path in h["paths"]) for h in hits[1:]
    )
    assert search(client, top_k=1)["hits"] == hits[:1]
    assert not search(client, zones=["B"])["hits"]
    assert not search(client, zones=["C"])["hits"]
    ref = hits[0]["ref"]
    version = result["release_id"]
    publish_version(client, settings, "换版")
    execute(client, submit(client))
    assert search(client)["release_id"] != version
    original = search(client, evidence_ref=ref, release_id=version)["hits"][0]
    assert "初版" in original["evidence"] and "换版" not in original["evidence"]
    for extra in (
        dict(evidence_ref=ref),
        dict(release_id=version, evidence_ref="../hidden"),
        dict(release_id=version, evidence_ref=ref, zones=["C"]),
    ):
        assert client.post(API, json={**PARAMS, **extra}).status_code in (404, 422)


def test_unavailable_not_gap_and_debug_not_public(kb, monkeypatch):
    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.modules.builds.indexes import IndexReader

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    denied = _seed_user_headers(
        settings, user_id="usr_debug", username="debug-user", role_id="user"
    )
    from datetime import UTC, datetime

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.projects.models import ProjectMember

    now = datetime.now(UTC)
    with create_session_factory(client.app.state.engine).begin() as db:
        db.add(
            ProjectMember(
                project_id="proj_kb",
                user_id="usr_debug",
                role_id="user",
                created_at=now,
                updated_at=now,
            )
        )
    assert client.post(API, json=PARAMS, headers=denied).status_code == 403
    for k in (0, 21):
        assert client.post(API, json={**PARAMS, "top_k": k}).status_code == 422
    assert not search(client, query="xyzmissing")["hits"]
    monkeypatch.setattr(IndexReader, "read_graph", lambda *_: [])
    assert client.post(API, json=PARAMS).status_code == 503
    client.headers.clear()
    for auth in (
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer null"},
        {"Authorization": "Basic invalid"},
    ):
        assert client.post(API, json=PARAMS, headers=auth).status_code == 401


def test_quarantine_explains_without_execution_and_rerank_degrades(warehouse, monkeypatch):
    from native_search_helpers import prepare_search
    from test_native_scoped_metrics import GMV as NET
    from test_native_scoped_metrics import OTHER as REFUND
    from warehouse_build_helpers import _next

    from semantica_agent.modules.retrieval import ranking

    client, gateway, _, _ = warehouse
    prepare_search(warehouse)
    url = URL.replace("proj_kb", "proj_dw")
    execute(client, submit(client, "full", url))
    api = API.replace("proj_kb", "proj_dw")

    def query(ref, **opts):
        return search(client, api, query=ref, channels=["c_graph", "lexical", "vector"], **opts)

    assert query(REFUND)["hits"][0]["sql_eligible"]
    codes = search(client, api, query="android", channels=["dim_values"])
    assert any(
        h["ref"] == "binding:air__sales_android" and h["sql_eligible"] for h in codes["hits"]
    )
    next(
        r
        for r in gateway.tables_rows
        if r["column_name"] == "paid_cny" and r["table_name"] == "other_orders"
    )["column_name"] = "refund_new"
    _next(warehouse)
    execute(client, submit(client, url=url))
    result = query(REFUND)
    hit = result["hits"][0]
    assert hit["ref"] == REFUND and hit["reasons"] and not hit["sql_eligible"]
    assert hit["zone"] == "C" and not hit["paths"] and hit["snippet"]
    assert query(NET)["hits"][0]["sql_eligible"]
    evidence = query(REFUND, release_id=result["release_id"], evidence_ref=REFUND)["hits"][0]
    assert all(evidence[key] is None for key in ("source_path", "anchor", "start_line", "end_line"))
    assert "其他销售额" in evidence["title"] and ".yaml" not in str(evidence)
    assert (
        "SUM(pay_amount)" not in evidence["evidence"] and "refund_new" not in evidence["evidence"]
    )

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(ranking, "rerank", timeout)
    fallback = query(REFUND, rerank_enabled=True)
    assert fallback["degraded"] and fallback["hits"] == result["hits"]


def test_fusion_four_channels_and_rerank_preserve_authority(warehouse, monkeypatch):
    from native_search_helpers import prepare_search

    from semantica_agent.modules.builds.indexes import LocalStores
    from semantica_agent.modules.retrieval import ranking

    client, _, _, _ = warehouse
    prepare_search(warehouse)
    vectors = []

    def embed(self, texts):
        vectors.extend(texts)
        return [[1.0] * 32 for text in texts]

    monkeypatch.setattr(LocalStores, "embed", embed)
    execute(client, submit(client, "full", URL.replace("proj_kb", "proj_dw")))

    def rerank(engine, settings, pid, query, texts):
        return [float(i) for i in range(len(texts))]

    monkeypatch.setattr(ranking, "rerank", rerank)
    options = dict(
        query="android",
        channels=["c_graph", "lexical", "dim_values", "vector"],
        top_k=20,
    )
    api = API.replace("proj_kb", "proj_dw")
    hits = search(client, api, **options)["hits"]
    assert hits == search(client, api, **options)["hits"]
    assert vectors[-1] == options["query"]
    best = hits[0]
    assert best["ref"].startswith("binding:air__") and set(best["scores"]) == set(
        options["channels"]
    )
    assert len({h["ref"] for h in hits}) == len(hits)
    reranked = search(client, api, **options, rerank_enabled=True)["hits"]
    assert all(h["rerank_score"] is not None for h in reranked)
    assert [h["zone"] for h in reranked] == sorted((h["zone"] for h in reranked), key="CAB".index)
    c_scores = [hit["rerank_score"] for hit in reranked if hit["zone"] == "C"]
    assert c_scores and c_scores == sorted(c_scores, reverse=True)
    physical = search(client, api, **options, zones=["B"])["hits"]
    assert physical and all(h["zone"] == "B" and not h["sql_eligible"] for h in physical)


def test_shared_chunk_never_connects_unmatched_expired_or_ambiguous_claims():
    from datetime import date

    from semantica_agent.modules.retrieval.catalog import Unit, supplements

    view = {"chunks": [], "mentions": []}
    units = {}
    for ref in ("start", "finance", "operations", "expired", "future"):
        view["chunks"].append(dict(id=ref, zone="A", source=ref + ":s", start_line=1, end_line=4))
        units[ref] = Unit(ref, "A", "document", ref, ref, ref)

    def mention(ref, scope="财务", start=None, end=None):
        view["mentions"].append(
            dict(
                mention_id=ref + scope,
                version_id=ref,
                section_id="s",
                start_line=1,
                end_line=2,
                normalized_term="退款",
                business_domain="机票",
                applicable_scope=scope,
                effective_from=start,
                effective_to=end,
            )
        )

    mention("start")
    mention("start", "运营")
    mention("finance")
    mention("operations", "运营")
    mention("expired", end="2025-01-01")
    mention("future", start="2027-01-01")
    for date_ in (date(2025, 1, 1), date(2026, 1, 1), date(2027, 1, 1)):
        finance = {"finance"}
        if date_.year == 2025:
            finance.add("expired")
        if date_.year == 2027:
            finance.add("future")
        for query, expected in (
            ("财务退款", finance),
            ("运营退款", {"operations"}),
            ("退款", set()),
            ("财务运营退款", set()),
            ("财务订单", set()),
        ):
            result = supplements(view, units, {"start"}, date_, query)
            assert set(result) == expected


def test_debug_only_custom_role_and_single_vector_read(kb, monkeypatch):
    from datetime import UTC, datetime

    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.builds.indexes import LocalStores
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.projects.models import ProjectMember

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    now = datetime.now(UTC)
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as db:
        db.add(
            IamRole(
                role_id="debug_only",
                name="仅调试",
                description="调试",
                permissions_json='["retrieval:debug"]',
                created_at=now,
                updated_at=now,
            )
        )
    user = _seed_user_headers(
        settings, user_id="usr_custom", username="custom", role_id="debug_only"
    )
    with factory.begin() as db:
        db.add(
            ProjectMember(
                project_id="proj_kb",
                user_id="usr_custom",
                role_id="debug_only",
                created_at=now,
                updated_at=now,
            )
        )
    reads = []
    get = LocalStores.get

    def count(self, kind, version):
        reads.append(kind)
        return get(self, kind, version)

    monkeypatch.setattr(LocalStores, "get", count)
    result = client.post(API, json={**PARAMS, "channels": ["lexical", "vector"]}, headers=user)
    assert result.is_success, result.text
    assert reads.count("vectors") == 1
    assert reads.count("graph") == 1


def test_graph_cache_respects_narrowed_visibility():
    from semantica_agent.modules.builds.views import ReleaseView
    from semantica_agent.modules.retrieval.ranking import rank
    from semantica_agent.modules.retrieval.schemas import DebugSearch

    def search(zones):
        data = dict(
            graph=[
                dict(
                    id="concept:x",
                    name="术语",
                    zone="C",
                    kind="concept",
                    payload={},
                    sources=["table:y"],
                    reverse_refs=[],
                ),
                dict(id="table:y", zone="B", kind="table", payload={}, sources=[], reverse_refs=[]),
            ],
            chunks=[],
            mentions=[],
            quarantine={},
        )
        result = rank(
            None,
            None,
            ReleaseView("project", "release", data, vectors={}),
            DebugSearch(query="术语", channels=["c_graph"], zones=zones, rerank_enabled=False),
        )
        return [(h.ref, h.paths) for h in result.hits]

    assert search(["C", "B"]) == [("concept:x", ["concept:x → table:y"]), ("table:y", [])]
    assert search(["C"]) == [("concept:x", [])]


def test_historical_card_preserves_case_duplicates_and_dictionary_order():
    from semantica_agent.modules.builds.lexicon import terms

    assert terms("grossRevenue 退票量 退票量", ["退票", "票"], "identifiers-v1") == [
        "grossRevenue",
        "退票量",
        "退票量",
        "退票",
        "票",
    ]


@pytest.mark.parametrize("position", [0, 7, 11, 31, 60, 117])
def test_table_search_shows_late_matching_column_to_reranker_and_keeps_evidence(
    monkeypatch, position
):
    from types import SimpleNamespace

    from semantica_agent.modules.retrieval import ranking
    from semantica_agent.modules.retrieval.schemas import DebugSearch

    columns = [dict(name=f"dummy_{n}", comment="其他字段") for n in range(max(60, position))]
    columns.insert(position, dict(name="net_amount", comment="净销售额", data_type="decimal"))
    table = dict(
        id="table:hive.dw.sales",
        zone="B",
        kind="table",
        sources=[],
        reverse_refs=[],
        payload=dict(columns=columns, table_comment="订单明细"),
    )
    release = SimpleNamespace(
        manifest=dict(graph=[table], mentions=[], chunks=[]),
        vectors={},
        project_id="test",
        release_id="a" * 32,
        storage_backend="postgresql",
        a_recall_enabled=True,
    )
    seen = []

    def rerank(engine, settings, pid, query, texts):
        seen.extend(texts)
        return [1.0]

    monkeypatch.setattr(ranking, "rerank", rerank)
    for query in ("净销售额", "NET_AMOUNT", "查询净销售额"):
        request = DebugSearch(query=query, channels=["lexical"], zones=["B"])
        hit = ranking.rank(None, None, release, request).hits[0]
        assert "net_amount" in hit.snippet and "净销售额" in seen[-1]
        assert len(hit.snippet) <= 480 and not hit.sql_eligible
        evidence = ranking.rank(
            None, None, release, request.model_copy(update={"evidence_ref": hit.ref})
        )
        assert "dummy_0" in evidence.hits[0].evidence and "net_amount" in evidence.hits[0].evidence


def test_debug_reports_effective_document_recall_even_without_hits():
    from types import SimpleNamespace

    from semantica_agent.modules.retrieval import ranking
    from semantica_agent.modules.retrieval.schemas import DebugSearch

    request = DebugSearch(query="退款", channels=["lexical"], zones=["A"])
    for current, original in [(True, True), (True, False), (False, True)]:
        release = SimpleNamespace(
            manifest=dict(graph=[], mentions=[], chunks=[], a_policy=dict(online_recall=original)),
            vectors={},
            project_id="test",
            release_id="a" * 32,
            storage_backend="postgresql",
            a_recall_enabled=current,
        )
        result = ranking.rank(None, None, release, request)
        assert not result.hits
        assert result.model_dump().get("a_recall_enabled") is (current and original)


def test_table_rerank_keeps_multi_channel_evidence_in_shortlist(monkeypatch):
    from types import SimpleNamespace

    from semantica_agent.modules.retrieval import ranking
    from semantica_agent.modules.retrieval.schemas import DebugSearch

    refs = [f"table:hive.dw.source_{i}" for i in range(10)]
    graph = [
        dict(id=ref, zone="B", kind="table", payload={}, sources=[], reverse_refs=[])
        for ref in refs
    ]
    release = SimpleNamespace(
        manifest=dict(graph=graph, mentions=[], chunks=[]),
        vectors=None,
        project_id="test",
        release_id="a" * 32,
        storage_backend="postgresql",
        a_recall_enabled=True,
    )
    channels = dict(lexical={ref: 10 - i for i, ref in enumerate(refs)}, vector={refs[0]: 1})
    monkeypatch.setattr(ranking, "candidates", lambda *args: channels)
    monkeypatch.setattr(ranking, "rerank", lambda *args: list(range(-10, 0)))
    request = DebugSearch(query="订单销售额", channels=["lexical", "vector"], zones=["B"])
    result = ranking.rank(None, None, release, request)
    assert result.hits[0].ref == refs[0]
    assert result.hits[0].rerank_score == -10
    assert result.hits[0].ranks == {"lexical": 1, "vector": 1}
    assert not result.degraded
