"""MCP and workbench properties over live turns, pinned releases and model selections."""

from concurrent.futures import ThreadPoolExecutor
from itertools import combinations, permutations, product
from threading import Barrier, Event

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from test_chat_runs import BODY, data, setup
from test_chat_runs import chat as chat
from test_cli_clarifications import resolve
from test_mcp_metadata import URL
from test_mcp_turn import URL as KB_URL
from test_mcp_validation_parity import web_grant
from test_project_mcp import account, call, initialize, rpc
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.mcp import evidence, router


def test_cancelled_turn_never_returns_late_tool_errors(chat, monkeypatch):
    # #10. Park every tool after admission. Release their error paths only after stop commits.
    client, pi, path = setup(chat)
    # Also race direct calls to the three tools hidden from online turns.
    assert len(router.BASE_TOOLS) == 10 and len(router.TOOLS) == 13
    admitted = Barrier(len(router.TOOLS) + 1, timeout=20)
    ready, release = Event(), Event()
    original = router.call_tool
    saved = {}

    def paused(*args):
        admitted.wait()
        assert release.wait(20)
        return original(*args)

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        token = {"Authorization": "Bearer " + req.mcp_token, "X-Semantica-Run-Id": req.run_id}
        saved["headers"] = initialize(client, token, KB_URL)
        saved["run_id"] = req.run_id
        ready.set()
        assert release.wait(30)
        yield {"type": "completed"}

    pi.stream = stream
    monkeypatch.setattr(router, "call_tool", paused)
    with ThreadPoolExecutor(len(router.TOOLS) + 1) as workers:
        turn = workers.submit(client.post, path + "/messages", json=BODY)
        try:
            assert ready.wait(20)
            pending = {
                t["name"]: workers.submit(
                    rpc, client, saved["headers"], "tools/call", dict(name=t["name"]), url=KB_URL
                )
                for t in router.TOOLS
            }
            admitted.wait()
            stopped = data(client.post(path + "/stop", json={"run_id": saved["run_id"]}))
            assert stopped["status"] == "cancelled"
        finally:
            release.set()
        assert turn.result().is_success
        assert {name: f.result().status_code for name, f in pending.items()} == dict.fromkeys(
            pending, 401
        )


@given(
    st.lists(st.sets(st.integers(0, 7)), max_size=5),
    st.sets(st.integers(0, 7)),
    st.sets(st.integers(0, 7)),
    st.integers(0, 8),
)
@example([{1}], {0, 1}, {0}, 2)
@example([{0}, {1}], {0, 1}, set(), 2)
def test_requested_roles_precede_metric_intersection(sources, eligible, specified, split):
    # #49, #58. A requested role that lacks a common mapping cannot fall back to another.
    rows = {
        i: dict(
            id=i,
            kind="binding",
            sql_eligible=i in eligible,
            payload=dict(concept_ref="airport" if i < split else "station", role_alias=f"gate_{i}"),
        )
        for i in range(8)
    }
    metrics = {f"m{i}": dict(kind="metric", sources=sorted(s)) for i, s in enumerate(sources)}
    scopes = {"airport": set(range(split)), "station": set(range(split, 8))}
    nodes = {**rows, **metrics, **{ref: dict(kind="concept") for ref in scopes}}
    query = " ".join(f"GATE_{i}" for i in specified)
    projection = {i: dict(column=f"gate_{i}") for i in range(1, 8, 2)}
    for i in projection:
        del rows[i]["payload"]["role_alias"]
    got = evidence.matching_bindings(query, nodes, projection, [*scopes, *metrics])
    for ref, ids in scopes.items():
        available = eligible & ids
        expected = (specified & available or available).intersection(*sources)
        assert [r["id"] for r in got[ref]] == sorted(expected)


@given(
    st.integers(0, evidence.READ_LIMIT),
    st.lists(st.integers(0, evidence.READ_LIMIT + 1), min_size=1),
)
@example(1, [0])
def test_pinned_read_budget_is_additive_and_refusals_are_atomic(prior, sizes):
    # #127. A failure must neither reset the meter nor invalidate unrelated registered hits.
    grants = {"kept": {"zone": "C"}}
    used = 0
    for size in [*sizes, evidence.READ_LIMIT - prior, 0, 1]:
        if used + prior + size > evidence.READ_LIMIT:
            before = dict(grants)
            with pytest.raises(AppError) as refused:
                evidence.charge(grants, size, prior_usage=prior)
            assert refused.value.code == "READ_BUDGET_EXCEEDED" and grants == before
        else:
            evidence.charge(grants, size, prior_usage=prior)
            used += size
        assert evidence.usage(grants) == used and grants["kept"] == {"zone": "C"}


@given(st.text(alphabet="出发机场承运人净销售额ßİσςΣΩAa", max_size=40), st.integers(1, 40))
@example("出票承运人", 3)
@example("ßΣς", 3)
def test_common_term_is_the_longest_folded_suffix_within_the_limit(label, length):
    # Disjoint prefixes prevent both a direct label hit and a whole-query match.
    name, query = "字段" + label, "统计" + label[-length:].upper()
    suffixes = [name[i:] for i in range(len(name)) if 3 <= len(name) - i <= 32]
    hits = [s for s in suffixes if s.casefold() in query.casefold()]
    assert evidence.matching_term(query, name, {}) == max(hits, key=len, default="")


def test_exclusive_choices_preserve_each_edge_without_inferring_transitivity():
    names = ("出发机场", "到达机场", "中转机场")
    refs = tuple(f"concept:{i}" for i in range(3))
    pairs = list(combinations(refs, 2))
    for mask in range(8):
        edges = {pair for i, pair in enumerate(pairs) if mask & (1 << i)}
        for order, reverse, is_dw in product(permutations(refs), (False, True), (False, True)):
            nodes = {}
            for ref in order:
                links = [
                    dict(type="mutually-exclusive", target=b)
                    for a, b in sorted(edges, reverse=reverse)
                    if a == ref
                ]
                payload = dict(display_name=names[refs.index(ref)], relations=links)
                nodes[ref] = dict(kind="concept", zone="C", payload=payload)
            groups = evidence.ambiguities("、".join(names), nodes, {}, is_dw)
            assert len(groups) == (1 if len(edges) == 3 else len(edges))
            found = set()
            for group in groups:
                rows = group["candidates"]
                assert sorted(group["term"].split("或")) == sorted(c["display_name"] for c in rows)
                found.update(combinations(sorted(c["entity_ref"] for c in rows), 2))
            assert found == edges


def test_cli_and_web_ambiguities_are_independent_of_case_and_top_k(warehouse):
    # #48, #58, #67, #128. Changing result size cannot select a business meaning.
    from native_query_helpers import GMV, OTHER, ambiguous, sql

    client, _, factory, _ = warehouse
    view = ambiguous(warehouse, titles=("GMV", "gmv"))
    cli = initialize(client, account(client, project="proj_dw")[0], URL)
    web = initialize(client, web_grant(client, factory, view, "GMV"), URL)
    choices = {GMV: "GMV", OTHER: "gmv"}
    for h, k, query in product((cli, web), (1, 2, 20), ("GMV", "gMv", "gmvSales")):
        result = call(client, h, url=URL, query=query, top_k=k, zones=["C"])
        (group,) = result["structuredContent"]["ambiguity_candidates"]
        assert {c["entity_ref"]: c["display_name"] for c in group["candidates"]} == choices

    options = [dict(key=r, evidence_ref=r, title=r, description=r) for r in choices]
    for selected in choices:
        call(client, cli, url=URL, query="GMV", zones=["C"], top_k=1)

        def ask(rows):
            response = call(
                client, cli, "request_clarification", URL, question="选择成交金额", options=rows
            )
            return response["structuredContent"]

        card = ask(options)
        assert ask(options[::-1]) == card
        chosen = data(resolve(client, "proj_dw", card, selected))
        assert ask(options) == chosen
        for target in choices:
            checked = call(client, cli, "validate_sql", URL, sql=sql(target), dialect="Doris")
            assert checked["structuredContent"]["valid"] is (selected == target)
        call(client, cli, url=URL, query=selected, zones=["C"])
        assert not resolve(client, "proj_dw", chosen, selected).is_success
