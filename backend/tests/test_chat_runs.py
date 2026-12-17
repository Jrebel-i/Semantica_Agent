"""Exercise persisted chat through the authenticated API, with a local pi transport."""

import json

from test_build_incremental import execute, submit
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import publish_version
from test_zone_b_publication import warehouse as warehouse


class Pi:
    def __init__(self):
        self.requests = []
        self.cancelled = []

    def stream(self, request):
        self.requests.append(request)
        yield {"type": "ready"}
        evidence = yield {"type": "search"}
        assert evidence["a_zone_chunks"]
        yield {"type": "text", "text": "已出票"}
        yield {"type": "text", "text": "且非测试单。"}
        yield {"type": "completed"}

    def cancel(self, run_id):
        self.cancelled.append(run_id)


def publish(client, settings, text="初版"):
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    publish_version(client, settings, text, "kb_gamma")
    execute(client, submit(client, "full", "/api/v1/builds/kb_gamma/jobs"))


def setup(chat):
    client, settings = chat
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET

    data(
        client.put(
            "/api/v1/admin/platform-sk",
            json=dict(
                base_url="https://litellm-gateway.internal.corp/v1",
                api_key=PLAT_LITELLM_SECRET,
                secret_action="replace",
                default_distill_model="qwen-plus",
                default_verify_model="qwen-max",
                expected_version=1,
            ),
        )
    )
    publish(client, settings)
    runtime = Pi()
    client.app.state.chat_sandbox = runtime
    sid = data(client.post(API, json=KB))["session_id"]
    return client, runtime, API + "/" + sid


BODY = dict(
    agent_runner="pi", model_id=KB["model_id"], content="订单口径", client_request_id="first"
)


def events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


def test_persist_before_push_and_replay_only_new_frames(chat):
    client, pi, path = setup(chat)
    response = client.post(path + "/messages", json=BODY)
    frames = events(response)
    assert response.headers["x-chat-run-id"] == frames[0]["run_id"]
    assert response.headers["x-chat-message-id"] == frames[0]["message_id"]
    run = data(client.get(path))["runs"][0]
    assert [e["data"] for e in run["events"]] == frames
    assert [e["event"] for e in run["events"]] == [
        "session.ready",
        "tool.call",
        "tool.result",
        "message.delta",
        "message.delta",
        "run.completed",
    ]
    assert frames[2]["citations"][0]["release_id"] == pi.requests[0].release_id
    assert "有效订单" in frames[2]["citations"][0]["detail"]
    assert frames[3]["delta"] + frames[4]["delta"] == "已出票且非测试单。"
    assert events(client.get(path + "/runs/" + run["run_id"] + "/events?after=3")) == frames[3:]
    assert events(client.post(path + "/messages", json=BODY)) == frames
    assert len(pi.requests) == 1


def test_cancel_blocks_late_output_and_cross_owner_replay(chat):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_agent_runners_and_probes import _seed_user

    client, pi, path = setup(chat)
    other = _seed_user(chat[1], user_id="usr_other", username="other", role_id="admin")
    ready, release = Event(), Event()

    def paused(req):
        pi.requests.append(req)
        yield {"type": "ready"}
        yield {"type": "search"}
        ready.set()
        release.wait(8)
        yield {"type": "text", "text": "迟到回复"}
        yield {"type": "completed"}

    pi.stream = paused
    with ThreadPoolExecutor() as worker:
        result = worker.submit(client.post, path + "/messages", json=BODY)
        try:
            assert ready.wait(8)
            rid = pi.requests[0].run_id
            assert (
                client.post(
                    path + "/messages", json=dict(BODY, client_request_id="second")
                ).status_code
                == 409
            )
            assert client.get(path + "/runs/" + rid + "/events", headers=other).status_code == 404
            assert (
                client.post(path + "/stop", headers=other, json={"run_id": rid}).status_code == 404
            )
            assert (
                client.get(path + "/runs/" + rid + "/events?project_id=dw_alpha").status_code == 404
            )
            stopped = data(client.post(path + "/stop", json={"run_id": rid}))
            assert stopped["status"] == "cancelled"
            assert data(client.post(path + "/stop", json={"run_id": rid})) == stopped
        finally:
            release.set()
        assert "迟到回复" not in result.result().text
    assert data(client.get(path))["runs"] == [stopped]
    assert rid in pi.cancelled


def test_release_changes_between_turns_keep_historical_citation(chat):
    client, pi, path = setup(chat)
    first = events(client.post(path + "/messages", json=BODY))
    publish(client, chat[1], "次版")
    second = events(client.post(path + "/messages", json=dict(BODY, client_request_id="second")))
    assert first[0]["release_id"] != second[0]["release_id"]
    assert first[2]["citations"][0]["release_id"] == first[0]["release_id"]
    assert second[2]["citations"][0]["release_id"] == second[0]["release_id"]
    assert events(client.get(path + "/runs/" + first[0]["run_id"] + "/events")) == first
    assert client.post(path + "/messages", json=dict(BODY, content="不同")).status_code == 409


def test_never_stream_split_sql_or_unretrieved_output(chat):
    client, pi, path = setup(chat)

    def wrong(req):
        yield {"type": "ready"}
        yield {"type": "text", "text": "无证据"}

    pi.stream = wrong
    response = client.post(path + "/messages", json=BODY)
    assert events(response)[-1]["code"] == "RUN_INTERRUPTED" and "无证据" not in response.text

    def raw(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "text", "text": "SE"}
        yield {"type": "text", "text": "LECT * FROM private_table"}
        yield {"type": "completed"}

    pi.stream = raw
    result = client.post(path + "/messages", json=dict(BODY, client_request_id="second"))
    assert events(result)[-1]["code"] == "RUN_INTERRUPTED"
    assert "message.delta" not in result.text and "private_table" not in client.get(path).text


def test_default_runtime_unavailable_no_local_fallback(chat):
    client, _ = chat
    client.app.state.chat_sandbox = None
    path = API + "/" + data(client.post(API, json=KB))["session_id"]
    assert client.post(path + "/messages", json=BODY).status_code == 503
    assert not data(client.get(path))["runs"]


def test_retrieval_failure_does_not_create_false_gap(chat, monkeypatch):
    from semantica_agent.modules.retrieval import ranking

    client, _, path = setup(chat)

    def failed(*args, **kwargs):
        raise OSError("internal provider detail")

    monkeypatch.setattr(ranking, "search", failed)
    response = client.post(path + "/messages", json=BODY)
    assert events(response)[-1]["code"] == "RETRIEVAL_FAILED"
    assert all(
        term not in response.text
        for term in ("gap.reported", "internal provider detail", "message.delta")
    )


def test_revocation_after_search_rejects_late_frames(chat):
    client, pi, path = setup(chat)

    def revoke(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        data(client.patch("/api/v1/projects/kb_gamma", json={"status": "archived"}))
        yield {"type": "text", "text": "不应显示"}
        yield {"type": "completed"}

    pi.stream = revoke
    response = client.post(path + "/messages", json=BODY)
    assert events(response)[-1]["code"] == "ACCESS_REVOKED"
    assert "不应显示" not in response.text


def test_validated_sql_uses_persisted_answer_slot(warehouse):
    from test_agent_runners_and_probes import DIGEST_PI_V1, FakeRunnerVerifier
    from test_build_sources import prepare_warehouse
    from test_join_proofs import JOIN, QUEUE, approved, release
    from test_mcp_metadata import cli
    from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
    from test_query_grain import LEFT, SQL

    SQL += " AND d.os_platform_code = 'android'"

    client = warehouse[0]
    state = client.app.state
    state.personal_model_gateway = PersonalGateway()
    from test_agent_runners_and_probes import runner_catalog

    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    prepare_warehouse(warehouse)
    digest, proof = approved(client)
    release(warehouse)
    state.chat_sandbox = Pi()

    def generate(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "sql", "sql": SQL}
        yield {"type": "completed"}

    state.chat_sandbox.stream = generate
    path = API + "/" + data(client.post(API, json=dict(KB, project_id="proj_dw")))["session_id"]
    response = client.post(
        path + "/messages",
        json=dict(BODY, content="按安卓端统计 metric:air__ticket_count", dialect="Presto"),
    )
    frames = events(response)
    assert "sql.validated" in response.text, response.text
    url = path + "/messages/" + frames[0]["message_id"] + "/revalidate-sql"
    assert data(client.post(url, json=dict(sql=SQL, dialect="Presto")))["valid"]
    vote = path + "/messages/" + frames[0]["message_id"] + "/upvote-ticket"
    from sqlalchemy import select

    from semantica_agent.modules.chat.models import ChatEvent

    with warehouse[2].begin() as db:
        event = db.scalar(select(ChatEvent).where(ChatEvent.event == "sql.validated"))
        original = event.payload
        event.payload = {k: v for k, v in original.items() if k != "verification_refs"}
    assert client.post(vote).status_code == 422
    with warehouse[2].begin() as db:
        db.scalar(select(ChatEvent).where(ChatEvent.event == "sql.validated")).payload = original
    receipt = data(client.post(vote))
    ticket = data(client.post("/api/v1/tickets/proj_dw/" + receipt["ticket_id"] + "/approve"))
    assert ticket["verified_dialect"] == "Presto" and ticket["verified_sql"].startswith(
        "【仅展示】"
    )
    assert LEFT in ticket["tables"] and "?" in ticket["verified_sql"]
    assert "= 1" not in ticket["verified_sql"] and "ready_to_execute" not in ticket
    key = receipt["ticket_id"]
    ask = cli(client)

    def read():
        result = ask("search_knowledge", query=ticket["question"], zones=["TICKETS"])
        assert not result["isError"], result
        return result["structuredContent"]["similar_tickets"]

    assert ticket["verified_sql"] and ticket["verified_sql"] != SQL
    assert read() == [
        dict(
            ticket_id=key,
            question=ticket["question"],
            verified_sql=ticket["verified_sql"],
            verified_dialect="Presto",
        )
    ]
    request = dict(revision=1, ref=JOIN, report_sha256=digest, reason="质量复查发现重复键")
    assert client.post(
        QUEUE + "/items/" + proof["proposal_id"] + "/revoke-join", json=request
    ).is_success
    assert not read()
