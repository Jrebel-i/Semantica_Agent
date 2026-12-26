"""Ranking and evidence from a pinned PG shortlist must respect the visible release."""

from contextlib import nullcontext
from dataclasses import replace
from itertools import permutations, product
from math import inf, nextafter
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.builds.lexicon import compile_terms, terms
from semantica_agent.modules.builds.views import ReleaseView
from semantica_agent.modules.retrieval import ranking
from semantica_agent.modules.retrieval.schemas import DebugSearch


def _table(ref, title=None, **payload):
    return dict(
        id=ref, zone="B", kind="table", name=title, payload=payload, sources=[], reverse_refs=[]
    )


@settings(derandomize=True, max_examples=100)
@given(
    text=st.text("aA_ßSS.12 订订单额", max_size=48),
    words=st.lists(st.text("aA_ßSS.12 订单额", max_size=5), max_size=15),
)
def test_compiled_dictionary_keeps_order_duplicates_overlap_and_case(text, words):
    vocabulary = [*words, "", "订单", "订", "SS", "ß", *reversed(words)]
    for version in ("identifiers-v1", "identifiers-v2", "mixed-v3"):
        supplied = vocabulary.copy()
        tokenize = compile_terms(supplied, version)
        assert tokenize(text) == terms(text, vocabulary, version)
        supplied.clear()
        for passage in (text, text + "ß订单", "", text[::-1], text):
            assert tokenize(passage) == terms(passage, vocabulary, version)


def test_only_direct_authorized_equalities_can_seed_the_dimension_index():
    for kind, eligible, field, value, op in product(
        ("binding", "concept"),
        (False, True),
        ("device", "other"),
        ("Android", "安卓", "3", ""),
        ("=", "!=", "like", "=="),
    ):
        expression = f" {field}\t{op} '{value}' "
        node = dict(
            kind=kind,
            sql_eligible=eligible,
            payload=dict(field="device", filter_predicate=expression),
        )
        accepted = kind == "binding" and eligible and field == "device" and op == "=" and value
        assert binding_literal(node) == (value if accepted else None)
        node["payload"]["filter_predicate"] += "AND active = 'Y'"
        assert binding_literal(node) is None


@settings(derandomize=True, max_examples=80)
@given(rows=st.lists(st.tuples(*(st.integers(-2, 2) for _ in range(3))), min_size=1, max_size=12))
def test_table_fusion_uses_channel_positions_and_dense_rerank_ties(rows):
    refs = [f"table:t{i}" for i in range(len(rows))]
    data = dict(graph=[_table(r) for r in refs], chunks=[], mentions=[])
    release = ReleaseView("demo", "v1", data)
    request = DebugSearch(query="销量", channels=["exact", "lexical"], zones=["B"], top_k=20)
    # The two card lists use a deterministic ref tie-break. Rerank ties share a position.
    lists = {
        ch: {r: rows[i][j] for i, r in enumerate(refs)} for j, ch in enumerate(request.channels)
    }
    positions = {
        r: {
            ch: sorted(vals, key=lambda k, v=vals: (-v[k], k)).index(r) + 1
            for ch, vals in lists.items()
        }
        for r in refs
    }
    initial = {r: 1.5 / (60 + p["exact"]) + 1 / (60 + p["lexical"]) for r, p in positions.items()}
    rerank = dict(zip(refs, [row[2] for row in rows], strict=True))
    distinct = sorted(set(rerank.values()), reverse=True)
    final = {r: initial[r] + 1 / (61 + distinct.index(rerank[r])) for r in refs}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ranking, "candidates", lambda *args: lists)
        patch.setattr(ranking, "rerank", lambda *args: [rerank[t.split()[0]] for t in args[-1]])
        result = ranking.rank(None, None, release, request)
    assert not result.degraded
    assert [h.ref for h in result.hits] == sorted(refs, key=lambda r: (-final[r], r))
    for hit in result.hits:
        assert hit.ranks == positions[hit.ref]
        assert hit.score == pytest.approx(final[hit.ref])


def test_cached_graph_and_pg_candidates_follow_each_change_in_visibility(monkeypatch):
    tables = [_table(f"table:t{i}", "销量" if i == 0 else None) for i in range(4)]
    tables[0]["reverse_refs"] = ["table:t3"]
    tables[1]["sources"] = ["table:t2"]
    concept = dict(
        id="concept:x",
        name="销量",
        zone="C",
        kind="concept",
        payload={},
        sources=[],
        reverse_refs=[],
    )
    data = dict(
        graph=[concept, *tables],
        chunks=[],
        mentions=[],
        quarantine={"concept:off": ["已停用"]},
        evidence={"concept:off": dict(payload=dict(display_name="销量", description="旧口径"))},
    )
    release = ReleaseView("demo", "v1", data)
    # A candidate referring to an absent or invisible unit cannot restore it.
    exact = {"concept:x": 1.0, "table:t0": 1.0, "table:absent": 1.0}
    monkeypatch.setattr(ranking, "candidates", lambda *args: dict(exact=exact))
    for target, zones, channels in product(
        (1, 2, 3, 1), (["B", "C"], ["B"], ["C"]), (["exact", "c_graph"], ["c_graph", "exact"])
    ):
        concept["sources"] = [f"table:t{target}"]
        request = DebugSearch(query="销量", channels=channels, zones=zones, rerank_enabled=False)
        reference = ranking.rank(None, None, replace(release, vectors={}), request)
        actual = ranking.rank(None, None, release, request)
        assert actual == reference
        if len(zones) == 2:
            assert {h.ref for h in actual.hits} == {
                "concept:x",
                "concept:off",
                "table:t0",
                f"table:t{target}",
            }
        for hit in reference.hits:
            assert hit.zone in zones
            evidence = request.model_copy(update={"evidence_ref": hit.ref})
            assert ranking.rank(None, None, release, evidence) == ranking.rank(
                None, None, replace(release, vectors={}), evidence
            )


def test_sentence_matches_dimension_aliases_and_visible_graph_without_identifier_prefixes():
    graph = [
        dict(_table(ref, title, ai_context=dict(synonyms=[alias])), zone="C", kind="concept")
        for ref, title, alias in [
            ("concept:device", "设备", "安卓端"),
            ("concept:air", "航司", "国航"),
            ("concept:sales", "净销售额", "GMV"),
            ("concept:other", "其他", "GMV2"),
            ("concept:fragment", "销售", "其他词"),
        ]
    ]
    graph[0]["sources"] = ["table:orders"]
    graph.append(_table("table:orders"))
    data = dict(
        graph=graph, chunks=[], mentions=[], quarantine={}, dictionary=["安卓端", "国航", "GMV"]
    )
    release = ReleaseView("demo", "v1", data, vectors={})

    def matches(query, channel):
        request = DebugSearch(query=query, channels=[channel], rerank_enabled=False)
        return {h.ref for h in ranking.rank(None, None, release, request).hits}

    query = "统计安卓端国航净销售额"
    for channel in ("exact", "dim_values", "c_graph"):
        assert matches("统计GMV2", channel) == {"concept:other"}
        assert matches("统计GMV", channel) == {"concept:sales"}
        assert not matches("统计GMV_rate", channel)
    assert matches(query, "exact") == {"concept:device", "concept:air"}
    data["dictionary"] = []
    assert matches(query, "dim_values") == {"concept:device", "concept:air"}
    assert {"concept:device", "concept:air", "concept:sales", "table:orders"} <= matches(
        query, "c_graph"
    )
    graph[0]["payload"]["ai_context"]["synonyms"] = ["苹果端"]
    assert "table:orders" not in matches(query, "c_graph")


def test_pg_shortlist_reads_only_needed_table_columns(monkeypatch):
    class Columns(list):
        reads = 0

        def __iter__(self):
            type(self).reads += 1
            return super().__iter__()

    for count in (1, 10, 100):
        tables = [
            _table(f"table:t{i}", columns=Columns([dict(name="sales")])) for i in range(count)
        ]
        release = ReleaseView("demo", "v1", dict(graph=tables, chunks=[], mentions=[]))
        request = DebugSearch(
            query="sales", channels=["lexical"], zones=["B"], rerank_enabled=False
        )
        monkeypatch.setattr(ranking, "candidates", lambda *args: dict(lexical={"table:t0": 1}))
        Columns.reads = 0
        assert ranking.rank(None, None, release, request).hits[0].snippet == "sales"
        assert Columns.reads <= 1


def test_page_size_never_changes_rerank_pool_or_hides_pinned_evidence(monkeypatch):
    refs = [f"table:t{i:02}" for i in range(51)]
    release = ReleaseView(
        "demo",
        "v1",
        dict(
            graph=[_table(r, columns=[dict(name="sales")]) for r in refs],
            chunks=[],
            mentions=[],
        ),
    )
    channels = dict(
        lexical={r: 1 for r in refs[:25]},
        vector={r: 1 for r in refs[25:50]},
    )
    monkeypatch.setattr(ranking, "candidates", lambda *args: channels)
    batches = []

    def rerank(*args):
        batches.append([t.split()[0] for t in args[-1]])
        return [float(i) for i in range(len(args[-1]))]

    monkeypatch.setattr(ranking, "rerank", rerank)
    expected = [r for pair in zip(refs[:25], refs[25:50], strict=True) for r in pair]
    for enabled in (True, False):
        previous = []
        for size in (1, 8, 20):
            request = DebugSearch(
                query="sales",
                channels=list(channels),
                top_k=size,
                zones=["B"],
                rerank_enabled=enabled,
            )
            page = ranking.rank(None, None, release, request)
            assert page.hits[: len(previous)] == previous
            previous = page.hits
            if enabled:
                assert batches[-1] == expected[:25]
            else:
                assert [h.ref for h in page.hits] == expected[:size]
            selected = request.model_copy(update={"evidence_ref": expected[-1]})
            (hit,) = ranking.rank(None, None, release, selected).hits
            assert hit.ref == expected[-1] and "sales" in hit.evidence
            missing = request.model_copy(update={"evidence_ref": refs[-1]})
            with pytest.raises(AppError) as exc:
                ranking.rank(None, None, release, missing)
            assert exc.value.code == "EVIDENCE_UNAVAILABLE"
    assert len(batches) == 3


@pytest.mark.parametrize("mode", ["off", "success", "timeout"])
def test_multi_zone_quota_and_fixed_rerank_pool(monkeypatch, mode):
    graph = [dict(_table(f"concept:{i:02}"), zone="C", kind="concept") for i in range(30)]
    graph.extend(_table(f"table:{i}") for i in range(4))
    chunks = [
        dict(
            id=f"doc:{i}",
            zone="A",
            source="v:s",
            text=f"doc:{i}",
            doc_id="d",
            version_id="v",
            section_id="s",
            start_line=1,
            end_line=1,
        )
        for i in range(2)
    ]
    data = dict(graph=graph, chunks=chunks, mentions=[], quarantine={})
    release = ReleaseView("demo", "v1", data)
    scores = {n["id"]: 1 for n in graph + chunks}
    monkeypatch.setattr(ranking, "candidates", lambda *args: dict(exact=scores))
    batches = []

    def rerank(*args):
        batches.append([text.split()[0] for text in args[-1]])
        if mode == "timeout":
            raise TimeoutError
        return [int(ref.startswith("table:")) for ref in batches[-1]]

    monkeypatch.setattr(ranking, "rerank", rerank)
    request = DebugSearch(query="销量", channels=["exact"], rerank_enabled=mode != "off")
    previous = set()
    for size in range(1, 11):
        page = ranking.rank(None, None, release, request.model_copy(update={"top_k": size}))
        refs = {h.ref for h in page.hits}
        assert len(refs) == size and previous <= refs
        previous = refs
        assert bool(page.degraded) == (mode == "timeout")
        zones = "".join(h.zone for h in page.hits)
        assert zones == "".join(sorted(zones, key="CAB".index))
        if size in (1, 2, 3, 8):
            best = mode == "success"
            assert (
                zones
                == {1: "B" if best else "C", 2: "CB" if best else "CA", 3: "CAB", 8: "CCCAABBB"}[
                    size
                ]
            )
        for zone in set(zones):
            positions = [h.ranks["exact"] for h in page.hits if h.zone == zone]
            assert positions == list(range(1, len(positions) + 1))
    if mode != "off":
        assert len(batches) == 10 and all(batch == batches[0] for batch in batches)
        assert len(batches[0]) == 25 and batches[0][:3] == ["concept:00", "doc:0", "table:0"]
    disabled = replace(release, a_recall_enabled=False)
    assert [h.zone for h in ranking.rank(None, None, disabled, request).hits] == list("CCCCBBBB")
    docs = replace(release, manifest=dict(data, graph=[]))
    assert [h.zone for h in ranking.rank(None, None, docs, request).hits] == ["A", "A"]


@pytest.mark.parametrize(
    ("params", "expected"), [("{}", 2.0), (None, 2.0), ('{"timeout_seconds": 3.5}', 3.5)]
)
def test_http_rerank_timeout_keeps_initial_hits(monkeypatch, params, expected):
    from semantica_agent.modules.builds import index_http

    service = SimpleNamespace(endpoint="https://fixture.invalid", version=1, params_json=params)
    db = SimpleNamespace(get=lambda *args: service)
    monkeypatch.setattr(ranking, "Session", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(ranking, "validate_infra_endpoint", lambda *args: None)
    monkeypatch.setattr(
        ranking, "resolve_credential_secret", lambda *a, **kw: SimpleNamespace(secret="demo")
    )
    calls = []

    def timeout(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise TimeoutError

    monkeypatch.setattr(index_http, "HTTPSConnection", timeout)
    data = dict(graph=[_table("table:orders", "订单")], chunks=[], mentions=[])
    release = ReleaseView("demo", "v1", data, vectors={})
    request = DebugSearch(query="订单", channels=["exact"], zones=["B"])
    result = ranking.rank(None, None, release, request)
    assert calls == [expected]
    assert result.degraded == ["重排不可用，已保留初排"]
    initial = ranking.rank(
        None, None, release, request.model_copy(update={"rerank_enabled": False})
    )
    assert result.hits == initial.hits


def test_corrupted_empty_rerank_params_degrades_cleanly(monkeypatch):
    from semantica_agent.modules.builds import index_http

    service = SimpleNamespace(endpoint="https://fixture.invalid", version=1, params_json="")
    db = SimpleNamespace(get=lambda *args: service)
    monkeypatch.setattr(ranking, "Session", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(ranking, "validate_infra_endpoint", lambda *args: None)
    monkeypatch.setattr(
        ranking, "resolve_credential_secret", lambda *a, **kw: SimpleNamespace(secret="demo")
    )
    calls = []
    monkeypatch.setattr(
        index_http, "HTTPSConnection", lambda *a, **kw: calls.append((a, kw))
    )
    data = dict(graph=[_table("table:orders", "订单")], chunks=[], mentions=[])
    release = ReleaseView("demo", "v1", data, vectors={})
    request = DebugSearch(query="订单", channels=["exact"], zones=["B"])
    result = ranking.rank(None, None, release, request)
    assert calls == []
    assert result.degraded == ["重排不可用，已保留初排"]


def test_local_signed_dimension_codes_do_not_bleed_positive_digits():
    from semantica_agent.modules.retrieval.postgres import dimension_terms, exact_terms

    for query, expected_in, forbidden in (
        ("-1", "-1", "1"),
        ("状态为-1", "-1", "1"),
        ("+1", "+1", "1"),
        ("状态为+1", "+1", "1"),
        ("A+1", "a+1", "a"),
        ("状态为A+1", "a+1", "a"),
        ("查询ORD-2026-01", "ord-2026-01", "2026"),
    ):
        exact = exact_terms(query.casefold(), ["-1", "+1", "1", "A", "A+1", "ORD-2026-01"])
        dims = dimension_terms(query.casefold(), exact)
        assert expected_in in exact and expected_in in dims
        assert forbidden not in exact and forbidden not in dims

    bindings = [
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
            ("dec", "小数项", "+1.5"),
            ("grade_a", "甲级项", "A"),
            ("grade_ap1", "甲加项", "A+1"),
            ("ord", "单号项", "ORD-2026-01"),
        )
    ]
    release = ReleaseView(
        "demo",
        "v1",
        dict(
            graph=bindings,
            chunks=[],
            mentions=[],
            quarantine={},
            dictionary=["-1", "+1", "1", "A", "A+1"],
        ),
        vectors={},
    )
    for query, expected in (
        ("-1", {"binding:neg"}),
        ("状态为-1", {"binding:neg"}),
        ("+1", {"binding:plus"}),
        ("状态为+1", {"binding:plus"}),
        ("状态为+1.5", {"binding:dec"}),
        ("状态为1", {"binding:pos"}),
        ("A", {"binding:grade_a"}),
        ("A+1", {"binding:grade_ap1"}),
        ("状态为A+1", {"binding:grade_ap1"}),
        ("查询ORD-2026-01", {"binding:ord"}),
    ):
        for channel in ("exact", "lexical", "dim_values"):
            req = DebugSearch(
                query=query,
                channels=[channel],
                zones=["C"],
                rerank_enabled=False,
            )
            assert {h.ref for h in ranking.rank(None, None, release, req).hits} == expected


def test_invalid_reranker_batches_preserve_the_complete_initial_ranking(monkeypatch):
    service = SimpleNamespace(endpoint="https://fixture.invalid", version=1)
    db = SimpleNamespace(get=lambda *args: service)
    monkeypatch.setattr(ranking, "Session", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(ranking, "validate_infra_endpoint", lambda *args: None)
    monkeypatch.setattr(
        ranking, "resolve_credential_secret", lambda *a, **kw: SimpleNamespace(secret="demo")
    )
    refs = ["table:a", "table:b"]
    rows = []
    monkeypatch.setattr(ranking.ModelClient, "rerank", lambda *args: rows)
    monkeypatch.setattr(ranking, "candidates", lambda *args: dict(exact=dict.fromkeys(refs, 1)))
    request = DebugSearch(query="销量", channels=["exact"], zones=["B"])
    for pid in ("demo", "other"):
        data = dict(graph=[_table(r) for r in refs], chunks=[], mentions=[])
        release = ReleaseView(pid, "v1", data)
        initial = ranking.rank(
            None, None, release, request.model_copy(update={"rerank_enabled": False})
        )
        for order in permutations(range(2)):
            rows = [dict(index=i, score=i + 0.25) for i in order]
            valid = ranking.rank(None, None, release, request)
            assert not valid.degraded
            assert {h.ref: h.rerank_score for h in valid.hits} == {"table:a": 0.25, "table:b": 1.25}
            for row in rows:
                i = row["index"]
                for key, invalid in (
                    ("index", [bool(i), float(i), str(i), -1, 2, 1 - i, None]),
                    ("score", [True, "0", None, float("inf"), float("nan"), 10**400]),
                ):
                    original = row[key]
                    for value in invalid:
                        row[key] = value
                        result = ranking.rank(None, None, release, request)
                        assert result.degraded == ["重排不可用，已保留初排"]
                        assert result.hits == initial.hits
                    row[key] = original


def test_local_query_vectors_follow_the_index_float32_contract(monkeypatch):
    ref = "table:orders"
    data = dict(
        graph=[_table(ref)],
        chunks=[dict(id="chunk", source=ref, zone="B")],
        mentions=[],
        index_config={"dim": 2},
    )
    release = ReleaseView("demo", "v1", data, vectors={"chunk": [1, 0]})
    request = DebugSearch(query="订单", channels=["vector"], zones=["B"], rerank_enabled=False)
    db = SimpleNamespace(get=lambda *args: None)
    batch = []
    store = SimpleNamespace(embed=lambda texts: batch)
    monkeypatch.setattr(ranking, "Session", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(ranking, "open_indexes", lambda *args: SimpleNamespace(stores=store))
    # Half of the smallest float32 subnormal ties to zero. The next double does not.
    half, largest = 2.0**-150, (2 - 2.0**-23) * 2.0**127
    magnitudes = (0.0, 1, 1e-50, half, nextafter(half, inf), largest, nextafter(largest, inf))
    values = [sign * value for sign, value in product((1, -1), magnitudes)]
    values.extend([10**400, True, None, "1", float("nan"), inf])
    for vector in [*map(list, product(values, repeat=2)), [1], [1, 0, 0]]:
        batch[:] = [vector]
        if (
            len(vector) == 2
            and all(type(v) in (int, float) and -largest <= v <= largest for v in vector)
            and max(map(abs, vector)) > half
        ):
            result = ranking.rank(None, None, release, request)
            if vector[0] > 0 and vector[1] == 0:
                assert [hit.ref for hit in result.hits] == [ref]
        else:
            with pytest.raises(AppError) as error:
                ranking.rank(None, None, release, request)
            assert (error.value.status_code, error.value.code) == (503, "RETRIEVAL_UNAVAILABLE")
