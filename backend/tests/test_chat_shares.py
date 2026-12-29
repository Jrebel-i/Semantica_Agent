"""A shared snapshot is separate from the source and from the reader's private copy."""

import secrets

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events, setup
from test_chat_sessions import API, data
from test_chat_sessions import chat as chat
from test_native_knowledge_topics import sources as sources
from test_personal_model_pool import SYNC
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.chat.models import ChatEvent, ChatRun
from semantica_agent.modules.chat.shares import ChatShare

BASE = "/api/v1/chat/shares/"
QUESTION = "本轮关于有效订单的口径和限制是什么？"
ANSWER = "本轮依据为有效订单。分母为零，暂不可取数。"


def evidence(client, mid, **fields):
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun).where(ChatRun.message_id == mid))
        event = db.get(ChatEvent, (run.run_id, 3))
        citation = dict(
            zone="C",
            ref="metric:orders",
            release_id=run.release_id,
            display_name="有效订单",
            id="meaning",
            excerpt="私密摘录",
            detail="私密详情",
            limitations=["分母为零", "暂不可取数"],
        )
        event.payload = dict(
            event.payload, citations=[event.payload["citations"][0], dict(citation, **fields)]
        )


def prepare(chat):
    client, pi, path = setup(chat)
    first = events(client.post(path + "/messages", json=BODY))[0]
    mid = first["message_id"]
    evidence(client, mid)
    preview = data(
        client.post(path + "/share-preview?project_id=kb_gamma", json=dict(message_id=mid))
    )
    assert set(preview) == {"question_summary", "answer_summary", "release_id", "preview_digest"}
    assert preview["question_summary"] == QUESTION and preview["answer_summary"] == ANSWER
    assert preview["release_id"] == first["release_id"]
    with Session(client.app.state.engine) as db:
        assert db.scalar(select(ChatShare)) is None
    share = dict(message_id=mid, expires_days=7, preview_digest=preview["preview_digest"])
    return client, path, share


def publish(client, path, share):
    created = data(client.patch(path, json={"share": share}))
    return BASE + created["shares"][0]["share_id"]


def test_preview_accepts_native_business_refs_only(chat):
    client, path, share = prepare(chat)
    mid = share["message_id"]
    for kind in ("metric", "scenario", "knowledge", "rule", "pending_metric", "field", "unknown"):
        evidence(client, mid, ref=f"{kind}:sales__orders")
        response = client.post(
            path + "/share-preview?project_id=kb_gamma", json=dict(message_id=mid)
        )
        # Structured scenario:/metric: are shareable; free-form knowledge:/rule: and
        # unallowed prefixes fail closed per S10.
        if kind in ("knowledge", "rule", "pending_metric", "field", "unknown"):
            assert response.status_code == 422 and response.json()["code"] == "CHAT_SHARE_UNSAFE"
        else:
            preview = data(response)
            assert preview["answer_summary"] == ANSWER
            assert set(preview) == {
                "question_summary",
                "answer_summary",
                "release_id",
                "preview_digest",
            }


def test_document_provenance_distinguishes_semantic_anchors():
    from semantica_agent.modules.chat.journal import document_option

    for kind in ("concept", "metric", "segment", "binding", "knowledge"):
        option = dict(evidence_ref=f"{kind}:orders#definition")
        assert not document_option(option)
        assert document_option(dict(option, zone="A"))
    assert document_option(dict(evidence_ref="quick_base/orders.md"))
    assert document_option(dict(evidence_ref="orders.md#L3-L6"))


def test_freeze_retains_independent_business_and_table_citations(chat):
    from test_zone_a_policy import API, change, execute

    client, path, share = prepare(chat)
    stored = publish(client, path, share)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        event = db.get(ChatEvent, (run.run_id, 3))
        table = dict(zone="B", ref="hive.air_dw.orders", release_id=run.release_id)
        event.payload = dict(event.payload, citations=[*event.payload["citations"], table])
    api = API.replace("proj_kb", "kb_gamma")
    job = data(client.post(api, json=change(data(client.get(api)))))
    execute(client, job["job_id"])
    run = data(client.get(path))["runs"][0]
    citations = run["events"][2]["data"]["citations"]
    replay = path + "/runs/" + run["run_id"] + "/events?after=3"
    for rows in ([e["data"] for e in run["events"]], events(client.get(replay))):
        assert {e["delta"] for e in rows if "delta" in e} == {""}
    assert [c["zone"] for c in citations] == ["C", "B"]
    assert client.get(stored).status_code == 404
    assert data(client.get(path))["shares"] == []
    assert ANSWER not in str(data(client.delete(stored)))
    message = dict(message_id=share["message_id"])
    preview_res = client.post(path + "/share-preview", json=message)
    assert preview_res.status_code == 422
    assert preview_res.json()["code"] == "CHAT_SHARE_UNSAFE"


def test_missing_visibility_hides_free_text(chat, monkeypatch):
    from semantica_agent.modules.builds import policy

    client, path, _ = prepare(chat)
    run = data(client.get(path))["runs"][0]
    assert "已出票" in str(run)

    def missing(*args):
        raise ValueError("unverified release")

    monkeypatch.setattr(policy, "baseline", missing)
    assert "已出票" not in str(data(client.get(path))["runs"])
    replay = path + "/runs/" + run["run_id"] + "/events?after=3"
    assert "已出票" not in str(events(client.get(replay)))


def test_pure_c_share_and_clone_survive_freeze(chat):
    from test_zone_a_policy import API as policy_api
    from test_zone_a_policy import change, execute

    client, path, share = prepare(chat)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        event = db.get(ChatEvent, (run.run_id, 3))
        event.payload = dict(event.payload, citations=event.payload["citations"][1:])
    message = dict(message_id=share["message_id"])
    preview = data(client.post(path + "/share-preview", json=message))
    url = publish(client, path, dict(share, preview_digest=preview["preview_digest"]))
    config = {key: BODY[key] for key in ("agent_runner", "model_id")}
    clone = data(client.post(url + "/clone", json=config))
    api = policy_api.replace("proj_kb", "kb_gamma")
    job = data(client.post(api, json=change(data(client.get(api)))))
    execute(client, job["job_id"])
    assert data(client.get(url))["answer_summary"] == ANSWER
    assert data(client.get(path))["shares"][0]["answer_summary"] == ANSWER
    expected = clone["shared_summary"]
    assert data(client.post(url + "/clone", json=config))["shared_summary"] == expected
    assert data(client.get(API + "/" + clone["session_id"]))["shared_summary"] == expected


def test_previous_share_policy_requires_a_new_preview(chat, monkeypatch):
    from semantica_agent.modules.chat import share_preview

    with monkeypatch.context() as patch:
        patch.setattr(share_preview, "_POLICY", "chat-share-v1")
        client, path, share = prepare(chat)
    response = client.patch(path, json={"share": share})
    assert response.status_code == 409 and response.json()["code"] == "CHAT_SHARE_PREVIEW_STALE"
    with Session(client.app.state.engine) as db:
        assert db.scalar(select(ChatShare)) is None


@pytest.mark.parametrize("mixed", [False, True])
def test_published_topic_alone_blocks_while_healthy_metric_turn_shares_metric_only(
    warehouse, sources, mixed
):
    from native_adp_helpers import build_release, native_files
    from native_adp_helpers import prepare as prepare_warehouse
    from native_query_helpers import chat_path
    from test_native_knowledge_topics import (
        GMV,
        PARA,
        REF,
        bind,
        commit,
        files,
        propose,
        shared,
        topic,
    )

    def stream(request):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "text", "text": "已核对。"}
        yield {"type": "completed"}

    client = warehouse[0]
    prepare_warehouse(warehouse)
    span = sources("结算流程")
    assets = files(shared()) if mixed else native_files()
    doc = topic(f"# 订单结算\n\n## 异常处理\n\n{PARA}\n")
    commit(client, propose(client, [*assets, doc], bind([span])))
    build_release(client)
    path = chat_path(client)
    client.app.state.chat_sandbox.stream = stream
    body = dict(BODY, content=GMV if mixed else REF, dialect="Doris")
    frames = events(client.post(path + "/messages", json=body))
    message = dict(message_id=frames[0]["message_id"])
    response = client.post(path + "/share-preview", json=message)
    if mixed:
        preview = data(response)
        assert PARA not in str(preview) and "订单结算" not in str(preview)
    else:
        assert response.status_code == 422 and response.json()["code"] == "CHAT_SHARE_UNSAFE"


def test_share_is_fixed_and_rechecks_access(chat):
    client, path, share = prepare(chat)
    url = publish(client, path, share)
    member = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    denied = _seed_user(chat[1], user_id="stranger", username="stranger", role_id="user")
    snapshot = data(client.get(url, headers=member))
    assert set(snapshot) == {
        "project_id",
        "share_id",
        "question_summary",
        "answer_summary",
        "release_id",
        "created_at",
        "expires_at",
    }
    assert snapshot["answer_summary"] == ANSWER and snapshot["question_summary"] == QUESTION
    assert client.get(url, headers=denied).status_code in (403, 404)
    assert client.get(url + "?project_id=dw_alpha", headers=member).status_code == 404
    assert client.delete(url, headers=member).status_code == 404
    assert client.get(path, headers=member).status_code == 404
    for title in ("已改名", "企" * 128):
        assert data(client.patch(path, json={"title": title}))["title"] == title
        assert data(client.get(url, headers=member)) == snapshot
    events(
        client.post(
            path + "/messages",
            json=dict(BODY, client_request_id="second", content="订单口径 新一轮"),
        )
    )
    assert data(client.get(url, headers=member)) == snapshot
    assert data(client.get(path))["shares"] == [snapshot]
    assert data(client.delete(url)) == snapshot
    assert client.get(url, headers=member).status_code == 404
    assert not data(client.get(path))["shares"]


def test_clone_is_private_and_independent(chat):
    from test_personal_model_pool import bind

    client, path, share = prepare(chat)
    url = publish(client, path, share)
    member = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    config = {key: BODY[key] for key in ("agent_runner", "model_id")}
    clone = url + "/clone"
    assert client.post(clone, json=config, headers=member).status_code == 412
    owner = dict(client.headers)
    client.headers.update(member)
    bind(client, key=secrets.token_urlsafe(24))
    data(client.post(SYNC))
    copy = data(client.post(clone, json=config))
    assert not copy["runs"] and not copy["shares"]
    assert copy["shared_summary"] == dict(
        question_summary=QUESTION,
        answer_summary=ANSWER,
        release_id=data(client.get(url))["release_id"],
    )
    private = API + "/" + copy["session_id"]
    for target, own, foreign in ((path, owner, member), (private, member, owner)):
        assert client.get(target, headers=foreign).status_code == 404
        rejected = client.patch(target, headers=foreign, json={"title": "other"})
        assert rejected.status_code == 404
        title = "原始会话" if target == path else "本人副本"
        assert data(client.patch(target, headers=own, json={"title": title}))["title"] == title
    renamed = data(client.get(private))
    assert renamed["shared_summary"] == copy["shared_summary"]
    assert renamed["title"] == "本人副本" and not renamed["runs"] and not renamed["shares"]
    data(client.delete(url, headers=owner))
    assert client.post(clone, json=config).status_code == 404
    assert data(client.get(private)) == renamed

    def check_copy(req):
        assert req.user_id == "peer" and not req.attachments and not req.skills
        yield {"type": "ready"}
        hit = yield {"type": "search"}
        assert hit["shared_summary"] == copy["shared_summary"] and hit["a_zone_chunks"]
        yield {"type": "text", "text": "本人新回复"}
        yield {"type": "completed"}

    client.app.state.chat_sandbox.stream = check_copy
    assert events(client.post(private + "/messages", json=BODY))[-2]["delta"] == "本人新回复"


def test_validation_notice_follows_metric_and_table_access_on_replay(warehouse, monkeypatch):
    from native_query_helpers import GMV, TABLES, ambiguous, chat_path, sql

    from semantica_agent.modules.builds import views

    client = warehouse[0]
    path = chat_path(client)
    ambiguous(warehouse)

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "sql", "sql": sql(GMV).replace("paid_cny", "missing_amount")}
        yield {"type": "completed"}

    client.app.state.chat_sandbox.stream = stream
    body = dict(BODY, content="统计一月出票成交额", dialect="Doris")
    frames = events(client.post(path + "/messages", json=body))
    assert "missing_amount" in frames[-2]["delta"] and GMV in frames[-2]["delta"]
    assert "_notice" not in str(frames[-2])
    replay = path + "/runs/" + frames[0]["run_id"] + "/events"
    for ref in (GMV, "table:" + TABLES[GMV], "metric:other"):
        monkeypatch.setattr(
            views, "live_source_restrictions", lambda *a, key=ref, **kw: (set(), {key: ["已撤回"]})
        )
        notice = events(client.get(replay, params={"after": frames[-2]["seq"] - 1}))[0]
        assert data(client.get(path))["runs"][0]["events"][-2]["data"] == notice
        assert ("missing_amount" in notice["delta"]) == (ref == "metric:other")
        assert (GMV in notice["delta"]) == (ref == "metric:other")
        assert "_notice" not in str(notice)

    # Old rejection frames had no structured notice metadata. The retrieval
    # summary can also mention a revoked dependency absent from the citations.
    with Session(client.app.state.engine) as db, db.begin():
        rid = frames[0]["run_id"]
        delta = db.get(ChatEvent, (rid, frames[-2]["seq"]))
        delta.payload = {k: v for k, v in delta.payload.items() if not k.startswith("_notice")}
        result = db.scalar(select(ChatEvent).filter_by(run_id=rid, event="tool.result"))
        result.payload = dict(result.payload, summary="映射漂移 metric:other missing_amount")
        cursor = result.seq - 1
    history = data(client.get(path))["runs"][0]["events"]
    for rows in ([e["data"] for e in history], events(client.get(replay + f"?after={cursor}"))):
        assert "missing_amount" not in str(rows) and "metric:other" not in str(rows)
        assert "禁止生成 SQL" in rows[-2]["delta"]
    late = events(client.get(replay, params={"after": frames[-2]["seq"] - 1}))
    assert "missing_amount" not in str(late)


def test_reject_unsafe_or_unfinished_snapshot(chat):
    client, path, share = prepare(chat)
    for days in (True, 1.0, 0, 2, 31):
        assert client.patch(path, json={"share": dict(share, expires_days=days)}).status_code == 422
    for raw in (
        "a.csv",
        "SELECT id FROM orders",
        "https://example.org",
        "a\nb",
        "密钥",
        "订单,客户,1234",
        "姓名：测试，工号：1234，金额：56元",
        BODY["content"],
        "已出票且非测试单。",
        "客户编号：1234567",
        "Ａ＠Ｂ",
        "   ",
    ):
        response = client.patch(path, json={"share": dict(share, answer_summary=raw)})
        assert response.status_code == 422, raw
    assert (
        client.patch(
            path + "?project_id=kb_gamma",
            headers={"X-Semantica-Project": "dw_alpha"},
            json={"share": share},
        ).status_code
        == 400
    )
    with Session(client.app.state.engine) as db, db.begin():
        db.scalar(select(ChatRun)).status = "cancelled"
    assert client.patch(path, json={"share": share}).status_code == 404
    # Restore consistency with the completed terminal event before loading history.
    with Session(client.app.state.engine) as db, db.begin():
        db.scalar(select(ChatRun)).status = "completed"
    assert not data(client.get(path))["shares"]


def test_preview_scope_safety_and_reverification(chat):
    client, path, share = prepare(chat)
    mid = share["message_id"]
    preview = path + "/share-preview"
    body = dict(message_id=mid)
    peer = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    assert client.post(preview, json=body, headers=peer).status_code == 404
    assert client.post(preview + "?project_id=dw_alpha", json=body).status_code == 404
    headers = {"X-Semantica-Project": "kb_gamma"}
    for query in ("kb_gamma", " kb_gamma ", " "):
        response = client.post(preview, params={"project_id": query}, headers=headers, json=body)
        assert data(response)["preview_digest"] == share["preview_digest"]
    conflict = client.post(preview + "?project_id=dw_alpha", headers=headers, json=body)
    assert conflict.status_code == 400 and conflict.json()["code"] == "PROJECT_CONTEXT_CONFLICT"
    assert client.post(preview, json=dict(body, question_summary="自行填写")).status_code == 422
    assert (
        client.patch(path, json={"share": dict(share, question_summary="自行填写")}).status_code
        == 422
    )
    second = events(client.post(path + "/messages", json=dict(BODY, client_request_id="second")))[
        0
    ]["message_id"]
    assert client.post(preview, json=dict(message_id=second)).json()["code"] == "CHAT_SHARE_UNSAFE"
    evidence(client, second)
    for changed in (dict(share, message_id=second), dict(share, preview_digest="tampered")):
        response = client.patch(path, json={"share": changed})
        assert response.status_code == 409 and response.json()["code"] == "CHAT_SHARE_PREVIEW_STALE"
    for fields in (
        dict(display_name="SELECT id FROM orders"),
        dict(display_name="https://example.org"),
        *(dict(display_name=f"{key}：甲") for key in ("姓名", "工号", "账号", "客户编号")),
        dict(release_id="other"),
        dict(limitations=["分母为零" * 150]),
        dict(zone="A"),
        dict(display_name=BODY["content"]),
        dict(display_name="有效订单" * 50),
        dict(display_name="  "),
        dict(limitations=None),
    ):
        evidence(client, mid, **fields)
        response = client.post(preview, json=body)
        assert response.status_code == 422 and response.json()["code"] == "CHAT_SHARE_UNSAFE"
    evidence(client, mid, display_name="新口径")
    assert client.patch(path, json={"share": share}).status_code == 409
    evidence(client, mid)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun).where(ChatRun.message_id == mid))
        run.release_id = "unavailable"
    assert client.patch(path, json={"share": share}).status_code == 409
    for changes, status in [
        ({"is_evaluation": True}, 404),
        ({"is_evaluation": False, "status": "running"}, 404),
        ({"status": "completed", "content": "独立物理核查 a.b.c id"}, 422),
    ]:
        with Session(client.app.state.engine) as db, db.begin():
            run = db.scalar(select(ChatRun).where(ChatRun.message_id == second))
            for key, value in changes.items():
                setattr(run, key, value)
        assert client.post(preview, json=dict(message_id=second)).status_code == status
    data(client.patch(path, json={"lifecycle": "archived"}))
    assert client.post(preview, json=body).status_code == 404
    assert not data(client.get(path))["shares"]


def test_preview_does_not_lock_the_project_or_session(chat):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql

    client, path, share = prepare(chat)
    engine = client.app.state.engine
    statements = []

    def record(conn, clauseelement, multiparams, params, execution_options):
        # SQLite omits FOR UPDATE. Compile the same ORM select for the production dialect.
        if clauseelement.is_select:
            sql = str(clauseelement.compile(dialect=postgresql.dialect()))
            if "FROM chat_sessions" in sql or "FROM projects" in sql:
                statements.append(sql)

    event.listen(engine, "before_execute", record)
    try:
        data(client.post(path + "/share-preview", json={"message_id": share["message_id"]}))
    finally:
        event.remove(engine, "before_execute", record)
    assert any("FROM chat_sessions" in sql for sql in statements)
    assert any("FROM projects" in sql for sql in statements)
    assert all("FOR UPDATE" not in sql for sql in statements)


def test_preview_requires_explicit_citation_metadata_and_active_project(chat):
    client, path, share = prepare(chat)
    body = {"message_id": share["message_id"]}
    for missing in (["limitations", "display_name"], ["limitations"], ["display_name"]):
        evidence(client, share["message_id"], excerpt="分母为零时留空")
        with Session(client.app.state.engine) as db, db.begin():
            event = db.scalar(select(ChatEvent).where(ChatEvent.event == "tool.result"))
            citation = dict(event.payload["citations"][1])
            for key in missing:
                del citation[key]
            event.payload = dict(event.payload, citations=[event.payload["citations"][0], citation])
        response = client.post(path + "/share-preview", json=body)
        assert response.status_code == 422 and response.json()["code"] == "CHAT_SHARE_UNSAFE"
    evidence(client, share["message_id"])
    data(client.patch("/api/v1/projects/kb_gamma", json={"status": "archived"}))
    archived = client.post(path + "/share-preview", json=body)
    assert archived.status_code == 409 and archived.json()["code"] == "PROJECT_ARCHIVED"


def test_only_selected_clarification_contributes_restrictions(chat):
    client, path, share = prepare(chat)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        event = db.get(ChatEvent, (run.run_id, 3))
        orders = dict(event.payload["citations"][1], display_name="订单量", limitations=[])
        refunds = dict(
            orders,
            id="refund",
            ref="metric:refunds",
            display_name="退票率",
            limitations=["分母为零时不返回数值"],
        )
        event.payload = dict(event.payload, citations=[orders, refunds])
        choice = db.get(ChatEvent, (run.run_id, 4))
        choice.event = "hitl.clarification"
        opts = [
            dict(key=c["id"], title=c["display_name"], evidence_ref=c["ref"])
            for c in (orders, refunds)
        ]
        choice.payload = dict(options=opts)
        run.clarification = dict(selected=orders["id"], options=opts)
        plan = db.get(ChatEvent, (run.run_id, 5))
        plan.event = "plan.proposed"
        plan.payload = dict(selected_option_key=orders["id"])
    preview = data(client.post(path + "/share-preview", json={"message_id": share["message_id"]}))
    assert "订单量" in preview["answer_summary"] and "分母" not in preview["answer_summary"]
    url = publish(client, path, dict(share, preview_digest=preview["preview_digest"]))
    assert data(client.get(url))["answer_summary"] == preview["answer_summary"]
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        run.clarification = dict(run.clarification, selected="refund")
        plan = db.scalar(select(ChatEvent).where(ChatEvent.event == "plan.proposed"))
        plan.payload = dict(selected_option_key="refund")
    preview = data(client.post(path + "/share-preview", json={"message_id": share["message_id"]}))
    assert "分母为零" in preview["answer_summary"]


def test_producer_restriction_preservation_and_unrecognized_rejection(chat):
    from types import SimpleNamespace

    from semantica_agent.modules.chat.producer import citations as build_citations

    client, path, share = prepare(chat)
    body = {"message_id": share["message_id"]}
    ctx = SimpleNamespace(evidence={}, detail_refs={})

    def run_with_description(description: str):
        generated = list(
            build_citations(
                client.app.state,
                ctx,
                {
                    "a_zone_chunks": [],
                    "b_zone_tables": [],
                    "c_zone_hits": [
                        {
                            "entity_ref": "metric:refund_rate",
                            "entity_kind": "metric",
                            "display_name": "退票率",
                            "description": description,
                            "source_path": "metrics.yaml",
                            "anchor": "metric:refund_rate",
                            "start_line": 1,
                            "end_line": 5,
                        }
                    ],
                },
            )
        )
        with Session(client.app.state.engine) as db, db.begin():
            run = db.scalar(select(ChatRun))
            event = db.get(ChatEvent, (run.run_id, 3))
            c = dict(generated[0], id="c1", release_id=run.release_id)
            event.payload = dict(event.payload, citations=[c])
        return client.post(path + "/share-preview", json=body)

    for wording in ("分母为零时留空", "分母等于零时不返回数值", "分母为 0 时留空"):
        res = run_with_description(wording)
        assert res.status_code == 200, (wording, res.text)
        assert "分母为零时不返回数值" in res.json()["data"]["answer_summary"], wording

    for wording in (
        "仅限财务审批后可看",
        "分母为零时按上期值填充",
        "分母为零时留空，仅允许财务人员查看",
        "不允许取数",
    ):
        blocked = run_with_description(wording)
        assert blocked.status_code == 422 and blocked.json()["code"] == "CHAT_SHARE_UNSAFE", wording


def test_multi_ref_clarification_preserves_all_selected_restrictions(chat):
    client, path, share = prepare(chat)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        event = db.get(ChatEvent, (run.run_id, 3))
        base = dict(event.payload["citations"][1])
        metric_a = dict(base, id="a", ref="metric:a", display_name="订单量", limitations=[])
        metric_b = dict(
            base,
            id="b",
            ref="metric:b",
            display_name="转化率",
            limitations=["分母为零时不返回数值"],
        )
        metric_c = dict(
            base, id="c", ref="metric:c", display_name="废弃口径", limitations=["暂不可取数"]
        )
        event.payload = dict(event.payload, citations=[metric_a, metric_b, metric_c])
        run.clarification = {
            "selected": "a",
            "options": [
                {
                    "key": "a",
                    "title": "订单量与转化率",
                    "evidence_ref": "metric:a",
                    "selected_refs": ["metric:a", "metric:b"],
                },
                {
                    "key": "c",
                    "title": "废弃口径",
                    "evidence_ref": "metric:c",
                    "selected_refs": ["metric:c"],
                },
            ],
        }
        choice = db.get(ChatEvent, (run.run_id, 4))
        choice.event = "hitl.clarification"
        choice.payload = dict(
            options=[
                dict(key="a", title="订单量与转化率", evidence_ref="metric:a"),
                dict(key="c", title="废弃口径", evidence_ref="metric:c"),
            ]
        )
        plan = db.get(ChatEvent, (run.run_id, 5))
        plan.event = "plan.proposed"
        plan.payload = dict(selected_option_key="a")
    preview = data(client.post(path + "/share-preview", json={"message_id": share["message_id"]}))
    assert "分母为零时不返回数值" in preview["answer_summary"]
    assert "暂不可取数" not in preview["answer_summary"]
    # Both projections must identify exactly the same option and evidence. A mismatched
    # event could otherwise silently replace the selected metric's restrictions.
    with Session(client.app.state.engine) as db:
        run = db.scalar(select(ChatRun))
        card = run.clarification
        event_key = (run.run_id, 4)
        event = db.get(ChatEvent, event_key).payload
    confirm = dict(share, preview_digest=preview["preview_digest"])
    for source in (card, event):
        first = source["options"][0]
        other = dict(first, evidence_ref="metric:c")
        for options in ([other], [first, other], [None, first], [], None):
            with Session(client.app.state.engine) as db, db.begin():
                run = db.scalar(select(ChatRun))
                changed = dict(source, options=options)
                run.clarification = changed if source is card else card
                db.get(ChatEvent, event_key).payload = changed if source is event else event
            res = client.post(path + "/share-preview", json={"message_id": share["message_id"]})
            assert res.status_code == 422 and res.json()["code"] == "CHAT_SHARE_UNSAFE"
            assert client.patch(path, json={"share": confirm}).status_code == 409
    assert not data(client.get(path))["shares"]
    with Session(client.app.state.engine) as db, db.begin():
        db.get(ChatEvent, event_key).payload = event
    # Missing or incomplete persisted clarification cards and invisible selected_refs fail closed.
    for broken_card in (
        None,
        {"options": [{"key": "a", "title": "订单量与转化率", "evidence_ref": "metric:a"}]},
        {"selected": "a"},
        {
            "selected": "a",
            "options": [
                {
                    "key": "a",
                    "title": "订单量与转化率",
                    "evidence_ref": "metric:a",
                    "selected_refs": ["metric:a", "metric:missing"],
                }
            ],
        },
    ):
        with Session(client.app.state.engine) as db, db.begin():
            run = db.scalar(select(ChatRun))
            run.clarification = broken_card
        res = client.post(path + "/share-preview", json={"message_id": share["message_id"]})
        assert res.status_code == 422 and res.json()["code"] == "CHAT_SHARE_UNSAFE", broken_card


def test_redacted_dependency_invalidates_preview_without_hiding_parent(chat, monkeypatch):
    from semantica_agent.modules.builds import views

    client, path, share = prepare(chat)
    evidence(
        client, share["message_id"], detail_refs=["metric:dependency"], source_path="metrics.yaml"
    )
    body = {"message_id": share["message_id"]}
    preview = data(client.post(path + "/share-preview", json=body))
    dependency, other = "metric:dependency", "metric:other"
    for blocked in ({other}, {dependency, other}, {dependency}, set()):
        causes = dict.fromkeys(blocked, ["已撤回"])
        monkeypatch.setattr(
            views, "live_source_restrictions", lambda *a, entries=causes, **kw: (set(), entries)
        )
        run = data(client.get(path))["runs"][0]
        hit = run["events"][2]["data"]
        replay = path + "/runs/" + run["run_id"] + "/events?after=2"
        assert events(client.get(replay))[0] == hit
        parent = hit["citations"][1]
        assert parent["ref"] == "metric:orders"
        assert not {"share_redacted", "detail_refs", "share_detail_refs"} & parent.keys()
        candidate = client.post(path + "/share-preview", json=body)
        if dependency in blocked:
            assert "detail" not in parent and parent["excerpt"] == parent["ref"]
            assert candidate.json()["code"] == "CHAT_SHARE_UNSAFE"
            update = dict(share, preview_digest=preview["preview_digest"])
            response = client.patch(path, json={"share": update})
            assert (
                response.status_code == 409
                and response.json()["code"] == "CHAT_SHARE_PREVIEW_STALE"
            )
        else:
            assert parent["detail"] == "私密详情" and data(candidate) == preview
        assert data(client.get(path))["shares"] == []


def test_physical_plan_marker_blocks_business_looking_question(chat):
    client, path, share = prepare(chat)
    with Session(client.app.state.engine) as db, db.begin():
        run = db.scalar(select(ChatRun))
        event = db.get(ChatEvent, (run.run_id, 4))
        event.event = "sql.validated"
        event.payload = dict(event.payload, plan_summary={"request_type": "physical_check"})
    response = client.post(path + "/share-preview", json=dict(message_id=share["message_id"]))
    assert response.status_code == 422 and response.json()["code"] == "CHAT_SHARE_UNSAFE"
    assert client.patch(path, json={"share": share}).status_code == 409
    assert not data(client.get(path))["shares"]


def test_expired_and_disabled_owner(chat, monkeypatch):
    from datetime import datetime, timedelta

    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat import shares
    from semantica_agent.modules.chat.models import ChatSession
    from semantica_agent.modules.iam.models import IamUser

    client, path, share = prepare(chat)
    url = publish(client, path, share)
    peer = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    response = client.get(url, headers=peer)
    expiry = datetime.fromisoformat(data(response)["expires_at"])
    assert response.headers["cache-control"] == "no-store"
    for offset in (-1000, -1, 0, 1, 1000):
        with monkeypatch.context() as context:
            instant = expiry + timedelta(microseconds=offset)
            context.setattr(shares, "_utc_now", lambda when=instant: when)
            assert bool(data(client.get(path))["shares"]) == (offset < 0)
            assert client.get(url, headers=peer).status_code == (200 if offset < 0 else 404)
    with monkeypatch.context() as context:
        context.setattr(shares, "_utc_now", lambda: expiry)
        assert (
            client.post(
                url + "/clone",
                headers=peer,
                json={k: BODY[k] for k in ("agent_runner", "model_id")},
            ).status_code
            == 404
        )
    with Session(client.app.state.engine) as db, db.begin():
        uid = db.scalar(select(ChatSession.owner_user_id))
        user = db.get(IamUser, uid)
        status = user.status
        user.status = "disabled"
    assert client.get(url, headers=peer).status_code == 404
    assert client.delete(url).status_code in (401, 403, 404)
    with Session(client.app.state.engine) as db, db.begin():
        db.get(IamUser, uid).status = status
    assert data(client.get(url, headers=peer)) == data(response)
    data(client.patch("/api/v1/projects/kb_gamma", json={"status": "archived"}))
    assert client.get(url, headers=peer).status_code == 404
    data(client.delete(url))
