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
    for version in ("identifiers-v1", "identifiers-v2"):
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
