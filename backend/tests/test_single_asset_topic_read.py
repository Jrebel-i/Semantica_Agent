"""S17.8 through project MCP, with approved native assets and pinned releases."""

from types import SimpleNamespace

import pytest
import yaml
from native_adp_helpers import MODEL, ONTOLOGY, build_release, data, prepare
from test_mcp_validation_parity import web_grant
from test_native_knowledge_topics import (
    BODY,
    PARA,
    PATH,
    REF,
    bind,
    commit,
    files,
    propose,
    shared,
    topic,
)
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import ADP, GMV, PROFIT, RATE
from test_project_mcp import ACCOUNTS, account, call, initialize, rpc
from test_zone_b_publication import warehouse as warehouse

URL = "/mcp/proj_dw"
DOC = "c_zone/" + PATH
SCENE = "c_zone/" + ONTOLOGY
METRICS = "c_zone/" + MODEL


def search(client, headers, query, k=1):
    result = call(client, headers, url=URL, query=query, zones=["C"], top_k=k)
    assert not result["isError"], result
    return result["structuredContent"]["c_zone_hits"]


def read(client, headers, path, **kwargs):
    return call(client, headers, "read_knowledge_doc", url=URL, zone="C", path=path, **kwargs)


def text(result):
    assert not result["isError"], result
    return result["content"][0]["text"]


def set_archive_policy(client, *, unfreeze=False):
    from test_zone_a_policy import change

    from semantica_agent.modules.jobs.usecases import run_claimed_job

    api = "/api/v1/builds/proj_dw/zone-a-policy"
    options = dict(mode="bootstrap", authorize_unfreeze=True) if unfreeze else {}
    job = data(client.post(api, json=change(data(client.get(api)), **options)))["job_id"]
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    policy = data(client.get(api))
    assert policy["mode"] == ("bootstrap" if unfreeze else "frozen")
    assert policy["online_recall"] is unfreeze
    return policy


def test_topic_links_follow_first_visible_paragraph_with_repeated_heading(warehouse, sources):
    from test_join_proofs import release

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.mcp import evidence
    from semantica_agent.modules.retrieval.catalog import catalog

    client = warehouse[0]
    prepare(warehouse)
    span = sources("结算流程")
    paragraphs = ["核对订单。", "核对到账。", "核对退款。"]
    raw = "# 结算\n\n" + "\n\n".join(paragraphs)
    commit(
        client,
        propose(
            client,
            [*files(shared()), topic(raw)],
            *(bind([span], p, f"p{i}") for i, p in enumerate(paragraphs, 1)),
        ),
    )
    current = release(warehouse)()
    view = current.manifest
    ctx = SimpleNamespace(evidence={})
    metric = next(n for n in view["graph"] if n["id"] == GMV)
    evidence.register(ctx.evidence, current, metric, evidence.location(metric))

    def follow(path, **kwargs):
        return evidence.read_c(current, ctx, ctx.evidence, dict(path=path, **kwargs))

    node = next(n for n in view["graph"] if n["id"] == REF)
    sections = list(reversed(node["payload"]["sections"]))
    view["topics"][REF]["sections"] = node["payload"]["sections"] = sections
    for i in range(1, 4):
        units = catalog(view, ["C"])
        links = [link for link in units[GMV].links if link.startswith(REF)]
        assert links == [f"{REF}#p{i}"]
        (link,) = follow(METRICS, anchor=GMV).references
        assert link["anchor"] == f"p{i}" and link["section_count"] == 4 - i
        assert follow(DOC, anchor=link["anchor"]).text == paragraphs[i - 1]
        view["quarantine"][links[0]] = ["项目来源已撤回"]
        with pytest.raises(AppError, match="出处不可用"):
            follow(DOC, anchor=link["anchor"])
        with pytest.raises(AppError, match="出处不可用"):
            follow(DOC)
    reading = follow(METRICS, anchor=GMV)
    assert not reading.references
    assert REF not in reading.text
    units = catalog(view, ["C"])
    assert not any(ref.startswith(REF) for ref in units)
    assert not any(link.startswith(REF) for link in units[GMV].links)
    assert REF not in units[GMV].text


def test_compact_topic_grant_for_three_hundred_paragraphs(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    span = sources("逐段说明")
    paragraphs = [f"第{i}段核对结算金额。" for i in range(1, 301)]
    raw = "# 结算\n\n" + "\n\n".join(paragraphs)
    commit(
        client,
        propose(
            client,
            [*files(shared()), topic(raw)],
            *(bind([span], p, f"p{i}") for i, p in enumerate(paragraphs, 1)),
        ),
    )
    build_release(client)
    graph = data(
        client.post(
            "/api/v1/retrieval/proj_dw/debug-search",
            json=dict(query=GMV, channels=["c_graph"], zones=["C"], rerank_enabled=False, top_k=20),
        )
    )
    chapters = [h for h in graph["hits"] if h["kind"] == "knowledge"]
    assert [h["ref"] for h in chapters] == [REF + "#p1"]
    assert GMV + " → " + REF + "#p1" in next(h["paths"] for h in graph["hits"] if h["ref"] == GMV)
    token, _ = account(client, project="proj_dw")
    h = initialize(client, token, URL)
    search(client, h, GMV)
    assert read(client, h, DOC, anchor="p300")["isError"]
    result = read(client, h, METRICS, anchor=GMV)
    assert not result["isError"], result
    assert len(text(result)) < 2048
    links = yaml.safe_load(text(result))["references"]
    assert len(links) == 1 and links[0]["section_count"] == 300
    for number in (1, 150, 300):
        line = number * 2 + 1
        section = read(client, h, DOC, anchor=f"p{number}", start_line=line, end_line=line)
        assert text(section) == paragraphs[number - 1]
        assert read(client, h, DOC, anchor=f"p{number}", start_line=line - 1)["isError"]
    assert read(client, h, DOC, anchor="p301")["isError"]
    assert read(client, h, METRICS, anchor=GMV, start_line=1)["isError"]


@pytest.mark.parametrize("field", ["impact_summary_json", "manifest_sha256", "evidence_sha256"])
def test_frozen_old_release_rechecks_damage_and_recovery(warehouse, sources, field):
    from native_adp_helpers import native_files
    from sqlalchemy import select

    from semantica_agent.modules.distillation.models import DistillationRevision

    client = warehouse[0]
    prepare(warehouse)
    commit(client, propose(client, native_files()))
    prop = propose(client, [topic()], bind([sources("证据损坏")]))
    commit(client, prop)
    rid = build_release(client)
    token, _ = account(client, project="proj_dw")
    h = initialize(client, token, URL)
    search(client, h, REF)
    search(client, h, GMV)
    assert text(read(client, h, DOC)) == BODY
    assert set_archive_policy(client)["release_id"] != rid
    query = select(DistillationRevision).filter_by(proposal_id=prop["proposal_id"])
    with warehouse[2].begin() as db:
        row = db.scalar(query)
        original = getattr(row, field)
        stale = (
            "{}"
            if field == "impact_summary_json"
            else ("1" if original[0] == "0" else "0") + original[1:]
        )
        setattr(row, field, stale)
    assert GMV in text(read(client, h, METRICS, anchor=GMV))
    assert read(client, h, DOC, anchor="p1")["isError"]
    assert not any(hit["entity_ref"] == REF for hit in search(client, h, REF, 8))
    with warehouse[2].begin() as db:
        setattr(db.scalar(query), field, original)
    assert any(hit["entity_ref"] == REF for hit in search(client, h, REF, 8))
    assert text(read(client, h, DOC)) == BODY


def test_web_scenario_follows_metric_and_topic_then_rechecks_history(
    warehouse, sources, monkeypatch
):
    from test_chat_runs import BODY as MESSAGE
    from test_chat_runs import events
    from test_chat_sandbox import Cluster
    from test_chat_sessions import API, KB
    from warehouse_build_helpers import _next

    from semantica_agent.modules.chat import sandbox
    from semantica_agent.modules.documents import snapshots
    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    state = client.app.state
    prepare(warehouse)
    docs = shared()
    scene = docs[ONTOLOGY]["annotations"]["semantica"]["scenarios"][0]
    scene.pop("knowledge_refs")
    scene["overview_metrics"] = [GMV]
    commit(client, propose(client, [*files(docs), topic()], bind([sources("结算流程")])))
    rid = build_release(client)
    web_grant(client, warehouse[2], SimpleNamespace(release_id=rid, storage_backend="postgresql"))
    runtime = sandbox.for_gateway(state.engine, **state.settings.chat_sandbox.model_dump())
    state.chat_sandbox = runtime
    cluster = Cluster()
    runtime._call = cluster.call
    received = []

    def execute(name, payload, *, stage=False):
        hits = payload["evidence"]["c_zone_hits"]
        received.append(hits)
        details = {h["entity_ref"]: h.get("detail", "") for h in hits}
        answer = (
            "核对金额与结算日"
            if "SUM(pay_amount)" in details.get(GMV, "") and details.get(REF) == PARA
            else "资料不足"
        )
        cluster.events[2]["assistantMessageEvent"]["delta"] = answer
        yield from cluster.execute(name, payload, stage=stage)

    runtime._execute = execute
    path = API + "/" + data(client.post(API, json=dict(KB, project_id="proj_dw")))["session_id"]

    def send(key):
        return events(
            client.post(
                path + "/messages",
                json=dict(MESSAGE, content=ADP, dialect="Doris", client_request_id=key),
            )
        )

    first = send("first")
    assert received[0][0]["entity_ref"] == ADP
    assert "核对金额与结算日" in str(first)
    citations = {c["ref"]: c for frame in first for c in frame.get("citations", [])}
    assert citations[REF]["detail"] == PARA and citations[REF]["anchor"] == "p1"
    assert GMV in citations[ADP]["detail"]
    with monkeypatch.context() as patch:
        patch.setattr(
            evidence, "READ_LIMIT", len(citations[ADP]["detail"]) + len(citations[GMV]["detail"])
        )
        second = send("second")
        assert "资料不足" in str(second) and "分段" in str(second)
        assert "SUM(pay_amount)" in str(received[1])
    set_archive_policy(client)

    def forbidden(*args, **kwargs):
        raise AssertionError("history reopened A")

    replay = path + "/runs/" + first[0]["run_id"] + "/events"
    with monkeypatch.context() as patch:
        patch.setattr(snapshots, "verified_payload", forbidden)
        assert PARA in str(data(client.get(path))) and PARA in str(events(client.get(replay)))
        mid = first[0]["message_id"]
        data(client.post(path + "/messages/" + mid + "/upvote-ticket"))
        data(
            client.post(
                path + "/corrections",
                json=dict(
                    message_id=mid,
                    target_entity_ref=GMV,
                    reason="核实口径",
                    expected_definition="按结算日计算",
                ),
            )
        )
    # Schema drift must not redact a reviewed definition from the conversation.
    from sqlalchemy import select

    from semantica_agent.modules.chat.models import ChatEvent

    def set_detail(label):
        with warehouse[2].begin() as db:
            event = db.scalar(
                select(ChatEvent).filter_by(run_id=first[0]["run_id"], event="tool.result")
            )
            rows = [dict(c) for c in event.payload["citations"]]
            parent = next(c for c in rows if c["ref"] == ADP)
            assert GMV in parent["detail_refs"]
            parent["detail"] = label
            event.payload = dict(event.payload, citations=rows)

    set_detail("按已审成交额计算")
    assert "按已审成交额计算" in str(events(client.get(replay)))
    next(c for c in warehouse[1].tables_rows if c["column_name"] == "paid_cny")["column_name"] = (
        "changed_amount"
    )
    _next(warehouse)
    monkeypatch.setattr(snapshots, "verified_payload", forbidden)
    for label in ("按已审成交额计算", citations[ADP]["detail"]):
        set_detail(label)
        for history in [data(client.get(path))["runs"][0]["events"], events(client.get(replay))]:
            rows = [c for f in history for c in f.get("data", f).get("citations", [])]
            assert any(c["ref"] == GMV and c.get("detail") for c in rows)
            assert next(c for c in rows if c["ref"] == ADP)["detail"] == label


def test_pinned_sections_and_revocation(warehouse, sources):
    client = warehouse[0]
    span = sources("结算流程")
    commit(client, propose(client, [topic()], bind([span])))
    rid = build_release(client)
    auth, sa = account(client, project="proj_dw")
    old = initialize(client, auth, URL)
    (hit,) = search(client, old, "结算")
    assert hit["entity_ref"] == REF and hit.get("source_path") == DOC
    assert (hit["anchor"], hit["start_line"], hit["end_line"]) == ("p1", 3, 3)
    from test_zone_c_git_commit import _seed_user_headers

    reader = _seed_user_headers(
        client.app.state.settings, user_id="usr_reader127", username="reader127", role_id="user"
    )
    membership = "/api/v1/projects/proj_dw/members"
    data(
        client.put(
            membership,
            json=dict(expected_version=1, members=[dict(user_id="usr_reader127", role_id="user")]),
        )
    )
    secret = data(
        client.post(
            ACCOUNTS,
            headers=reader,
            json=dict(
                project_id="proj_dw", name_suffix="reader", scope="knowledge_read", expires_days=30
            ),
        )
    )["client_secret"]
    other = initialize(
        client,
        {"Authorization": "Bearer " + secret, "Accept": "application/json, text/event-stream"},
        URL,
    )
    search(client, other, REF)
    assert text(read(client, other, DOC)) == BODY
    data(client.put(membership, json=dict(expected_version=2, members=[])))
    denied = rpc(
        client,
        other,
        "tools/call",
        dict(name="read_knowledge_doc", arguments=dict(zone="C", path=DOC)),
        url=URL,
    )
    assert denied.status_code == 403 and PARA not in denied.text
    assert text(read(client, old, DOC)) == BODY
    intro = "本版以到账为准。"
    updated = BODY.replace(PARA, intro + "\n\n" + PARA)
    commit(client, propose(client, [topic(updated, "update")], bind([span], intro)))
    assert build_release(client) != rid
    fresh = initialize(client, auth, URL)
    (hit,) = search(client, fresh, "结算")
    assert (hit["anchor"], hit["start_line"], hit["end_line"]) == ("p2", 5, 5)
    assert text(read(client, old, DOC, anchor="p1", start_line=3, end_line=3)) == PARA
    assert text(read(client, fresh, DOC, anchor="p2")) == PARA
    for args in [
        dict(anchor="p1"),
        dict(anchor="p2", start_line=4),
        dict(anchor="p2", end_line=6),
        dict(start_line=5),
    ]:
        assert read(client, fresh, DOC, **args)["isError"]
    assert read(client, old, DOC, anchor="p2")["isError"]
    assert read(client, fresh, DOC.replace("air/", "other/"), anchor="p2")["isError"]
    assert rpc(client, fresh, "tools/list", url="/mcp/proj_kb").status_code == 403
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
            json={"is_deprecated": True},
        )
    )
    for h in old, fresh:
        assert read(client, h, DOC)["isError"]
        assert not search(client, h, "结算")
    assert client.delete(ACCOUNTS + "/" + sa).is_success
    assert (
        rpc(
            client,
            old,
            "tools/call",
            dict(name="read_knowledge_doc", arguments=dict(zone="C", path=DOC)),
            url=URL,
        ).status_code
        == 401
    )


def test_registered_dependencies_and_shared_budget(warehouse, sources, monkeypatch):
    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    prepare(warehouse)
    span = sources("结算说明")
    commit(client, propose(client, [*files(shared()), topic()], bind([span])))
    rid = build_release(client)
    auth, _ = account(client, project="proj_dw")
    calls = len(warehouse[1].submit_calls)
    view = SimpleNamespace(release_id=rid, storage_backend="postgresql")
    for query in ("机票", "利润率", "机票 ADP"):
        results = data(
            client.post(
                "/api/v1/retrieval/proj_dw/debug-search",
                json=dict(query=query, channels=["exact"], zones=["C"], release_id=rid),
            )
        )
        assert ADP in {row["ref"] for row in results["hits"]}
    for token in (auth, web_grant(client, warehouse[2], view, ADP)):
        h = initialize(client, token, URL)
        (scene,) = search(client, h, ADP)
        assert scene.get("anchor") == ADP and scene["source_path"] == SCENE
        assert scene["start_line"] is scene["end_line"] is None
        assert read(client, h, DOC, anchor="p1")["isError"]
        assert read(client, h, METRICS, anchor=GMV)["isError"]
        assert read(client, h, SCENE, start_line=1)["isError"]
        body = text(read(client, h, SCENE))
        assert "待绑定" in body and RATE in body and DOC in body and "p1" in body
        assert span["doc_id"] not in body and PROFIT + "\n" not in body
        with monkeypatch.context() as patch:
            patch.setattr(evidence, "READ_LIMIT", len(body) + len(PARA))
            assert "分段" in str(read(client, h, DOC))
            assert text(read(client, h, DOC, anchor="p1")) == PARA
            search(client, h, "结算")
            assert "分段" in str(read(client, h, DOC, anchor="p1"))
        assert "选择" in str(read(client, h, SCENE))
        assert read(client, h, SCENE, anchor=GMV)["isError"]
        assert read(client, h, METRICS, anchor=GMV, end_line=1)["isError"]
        formula = text(read(client, h, METRICS, anchor=GMV))
        assert yaml.safe_load(formula)["ref"] == GMV and "SUM(pay_amount)" in formula
        assert PROFIT in text(read(client, h, SCENE, anchor=RATE))
        assert "结算收入" in text(read(client, h, SCENE, anchor=PROFIT))
        with monkeypatch.context() as patch:
            patch.setattr(evidence, "READ_LIMIT", len(BODY) + len(body))
            search(client, h, "结算")
            assert "分段" in str(read(client, h, DOC))
            if token is not auth:
                assert client.delete(URL, headers=h).is_success
                h = initialize(client, token, URL)
                assert search(client, h, REF)[0]["anchor"] == "p1"
                assert "分段" in str(read(client, h, DOC))
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
            json=dict(is_deprecated=True),
        )
    )
    assert read(client, h, DOC, anchor="p1")["isError"]
    search(client, h, ADP)
    scene = text(read(client, h, SCENE, anchor=ADP))
    assert REF not in scene and DOC not in scene and GMV in scene
    assert REF not in text(read(client, h, METRICS, anchor=GMV))
    assert len(warehouse[1].submit_calls) == calls


def test_web_turn_reads_one_chapter_and_filters_replay(warehouse, sources, monkeypatch):
    from test_chat_runs import BODY as MESSAGE
    from test_chat_runs import Pi, events
    from test_chat_sessions import API, KB

    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    span = sources("结算要求")
    commit(
        client,
        propose(
            client,
            [topic(BODY + "\n另一个段落。")],
            bind([span]),
            bind([span], "另一个段落。", "p2"),
        ),
    )
    rid = build_release(client)
    web_grant(client, warehouse[2], SimpleNamespace(release_id=rid, storage_backend="postgresql"))
    runtime = Pi()
    client.app.state.chat_sandbox = runtime
    path = API + "/" + data(client.post(API, json=dict(KB, project_id="proj_dw")))["session_id"]
    captured = []

    def stream(req):
        yield {"type": "ready"}
        result = yield {"type": "search"}
        captured.append(result)
        token = {"Authorization": "Bearer " + req.mcp_token, "X-Semantica-Run-Id": req.run_id}
        h = initialize(client, token, URL)
        captured.append(read(client, h, DOC, anchor="p1"))
        captured.append(read(client, h, DOC, anchor="p1"))
        yield {"type": "text", "text": "已核对。"}
        yield {"type": "completed"}

    runtime.stream = stream
    monkeypatch.setattr(evidence, "READ_LIMIT", 2 * len(PARA))
    response = client.post(path + "/messages", json=dict(MESSAGE, content="结算", dialect="Doris"))
    frames = events(response)
    citation = next(c for f in frames for c in f.get("citations", []) if c["ref"] == REF)
    assert citation["source_path"] == DOC and citation["anchor"] == "p1"
    assert citation["detail"] == PARA and captured[0]["c_zone_hits"][0]["detail"] == PARA
    assert citation["start_line"] == citation["end_line"] == 3 and citation["release_id"] == rid
    assert text(captured[1]) == PARA and "分段" in str(captured[2])
    assert PARA in str(data(client.get(path)))
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
            json=dict(is_deprecated=True),
        )
    )
    assert PARA not in str(data(client.get(path)))
    assert (
        client.post(
            path + "/corrections",
            json=dict(
                message_id=frames[0]["message_id"],
                target_entity_ref=REF,
                reason="口径变更",
                expected_definition="按本期结算",
            ),
        ).status_code
        == 422
    )


@pytest.mark.parametrize("line", [3, 7])
def test_evaluation_projects_visible_chapter_locations(warehouse, sources, monkeypatch, line):
    from test_chat_runs import Pi
    from test_eval_runs import ROOT, START, approve, process
    from test_eval_runs import URL as CASES

    from semantica_agent.modules.builds import dispatch
    from semantica_agent.modules.chat import sandbox

    client = warehouse[0]
    span = sources("结算评测")
    body = BODY.replace("\n\n", "\n" * (line - 1))
    commit(client, propose(client, [topic(body)], bind([span])))
    rid = build_release(client)
    web_grant(client, warehouse[2], SimpleNamespace(release_id=rid, storage_backend="postgresql"))
    runtime = Pi()

    def stream(req):
        yield {"type": "ready"}
        result = yield {"type": "search"}
        assert result["c_zone_hits"][0]["anchor"] == "p1"
        yield {"type": "text", "text": "已核对。"}
        yield {"type": "completed"}

    runtime.stream = stream
    monkeypatch.setattr(sandbox, "for_gateway", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda *args: None)
    approve(
        client,
        dict(question="结算", references=[REF + "#p1"]),
        CASES.replace("kb_gamma", "proj_dw"),
    )
    root = ROOT.replace("kb_gamma", "proj_dw")
    report_url = root + "/" + data(client.post(root, json=START))["run_id"]
    assert process(client) == "succeeded"
    item = data(client.get(report_url))["items"][0]
    assert item["recall"] == 1 and item["sources"] == [
        dict(ref=REF, source_path=DOC, anchor="p1", start_line=line, end_line=line)
    ]
    with monkeypatch.context() as patch:
        from semantica_agent.modules.documents import snapshots

        set_archive_policy(client)

        def forbidden(*args, **kwargs):
            raise AssertionError("evaluation reopened A")

        patch.setattr(snapshots, "verified_payload", forbidden)
        assert data(client.get(report_url))["items"][0]["sources"] == item["sources"]
    set_archive_policy(client, unfreeze=True)
    data(
        client.patch(
            "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
            json=dict(is_deprecated=True),
        )
    )
    assert data(client.get(report_url))["items"][0]["sources"] == []


def test_frozen_topic_and_old_session_never_open_a(warehouse, sources, monkeypatch):
    from warehouse_build_helpers import _next

    from semantica_agent.modules.documents import snapshots
    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    prepare(warehouse)
    span = sources("授权说明")
    commit(client, propose(client, [*files(shared()), topic()], bind([span])))
    build_release(client)
    auth, _ = account(client, project="proj_dw")
    old = initialize(client, auth, URL)
    search(client, old, ADP)
    policy = set_archive_policy(client)
    web = web_grant(
        client,
        warehouse[2],
        SimpleNamespace(release_id=policy["release_id"], storage_backend="postgresql"),
        ADP,
    )
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(1)
        raise AssertionError("unexpected A snapshot access")

    warehouse[1].tables_rows[0]["table_comment"] = "更新的表说明"
    _next(warehouse)
    monkeypatch.setattr(snapshots, "verified_payload", forbidden)
    monkeypatch.setattr(evidence, "verified_payload", forbidden)
    for h in (old, initialize(client, auth, URL), initialize(client, web, URL)):
        search(client, h, ADP)
        assert DOC in text(read(client, h, SCENE, anchor=ADP))
        assert DOC in text(read(client, h, METRICS, anchor=GMV))
        assert text(read(client, h, DOC, anchor="p1")) == PARA
    assert not calls


def test_public_concept_binding_segment_and_pending_explanation(warehouse):
    from native_adp_helpers import MAPPING
    from test_chat_choices import ask
    from test_native_scenarios_pending import tree
    from test_native_scoped_metrics import AIRPORT, ANDROID, DEPART, prepare_tables, roles

    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    docs = roles()
    docs[ONTOLOGY]["annotations"] = tree()[ONTOLOGY]["annotations"]
    docs[ONTOLOGY]["annotations"]["semantica"]["rules"] = [
        dict(
            ref="rule:air__airport",
            display_name="机场范围",
            scope="机票",
            description="只统计实际起降机场",
            concept_refs=[AIRPORT],
        )
    ]
    commit(client, propose(client, files(docs)))
    build_release(client)
    token, _ = account(client, project="proj_dw")
    h = initialize(client, token, URL)
    for ref, path, expected in [
        (AIRPORT, SCENE, "只统计实际起降机场"),
        (DEPART, "c_zone/" + MAPPING, "role_alias: departure"),
        (ANDROID, "c_zone/" + MAPPING, "Android"),
    ]:
        assert search(client, h, ref)[0]["anchor"] == ref
        assert expected in text(read(client, h, path, anchor=ref))
    decision, result, _ = ask(client, "统计利润率")
    assert not decision.can_generate_sql and not decision.reason
    pending = next(item for item in result["c_zone_hits"] if item["entity_ref"] == RATE)
    assert pending["anchor"] == RATE and "dialect_expressions" not in pending


def test_two_hundred_metrics_isolated_read_and_stale_grants(warehouse, monkeypatch):
    from copy import deepcopy

    from test_native_scoped_metrics import documents, extension

    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    prepare(warehouse)
    docs = documents()
    metrics = docs[MODEL]["datasets"][0]["metrics"]
    for index in range(1, 200):
        metric = deepcopy(metrics[0])
        metric.update(name=f"sibling_{index}", display_name=f"旁项{index}", description="其他口径")
        metric.pop("ai_context")
        extension(metric)["ref"] = f"metric:air__sibling_{index}"
        metrics.append(metric)
    proposal = propose(client, files(docs))
    commit(client, proposal)
    build_release(client)
    auth, _ = account(client, project="proj_dw")
    h = initialize(client, auth, URL)
    sibling = "metric:air__sibling_1"
    search(client, h, sibling)
    assert sibling in text(read(client, h, METRICS, anchor=sibling))
    search(client, h, GMV)
    assert read(client, h, METRICS, anchor="metric:air__sibling_50")["isError"]
    original = evidence.read_release

    def with_extension(*args, **kwargs):
        release = original(*args, **kwargs)
        asset = next(n for n in release.manifest["graph"] if n["id"] == GMV)
        asset["payload"]["nonportable_extensions"].append(
            dict(vendor_name="UNRECOGNIZED", data={"raw": "不得展示"})
        )
        asset["payload"]["evidence_refs"] = ["受限证据"]
        return release

    monkeypatch.setattr(evidence, "read_release", with_extension)
    body = text(read(client, h, METRICS, anchor=GMV))
    assert GMV in body and "SUM(pay_amount)" in body
    assert all(
        value not in body for value in ("旁项", "sibling_", "UNRECOGNIZED", "不得展示", "受限证据")
    )
    from dataclasses import replace

    monkeypatch.setattr(
        evidence,
        "read_release",
        lambda *a, **kw: replace(original(*a, **kw), manifest_digest="stale"),
    )
    assert read(client, h, METRICS, anchor=GMV)["isError"]
