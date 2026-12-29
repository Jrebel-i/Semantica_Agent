"""Exercise persisted chat through the authenticated API, with a local pi transport."""

import json
from itertools import pairwise, product

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from test_build_incremental import execute, submit
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import publish_version, put_migration_models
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

    data(put_migration_models(client, api_key=PLAT_LITELLM_SECRET))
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


def test_idle_ping_is_not_journaled_and_terminal_frame_stops_heartbeats(chat):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_chat_grants import start

    from semantica_agent.modules.chat import journal
    from semantica_agent.modules.chat.models import ChatRun

    factory, _, _ = start(chat)
    with factory() as db:
        sid = db.get(ChatRun, "r1").session_id
    request = SimpleNamespace(
        app=chat[0].app,
        state=SimpleNamespace(observation=SimpleNamespace(failed=False)),
        is_disconnected=AsyncMock(side_effect=[False, False, True]),
    )
    response = journal.subscribe(
        request,
        sid,
        "r1",
        "kb_gamma",
        0,
        lambda *_: None,
        heartbeat_seconds=0,
    )

    async def consume():
        stream = response.body_iterator
        assert await anext(stream) == ": ping\n\n"
        with factory.begin() as db:
            run = journal.find(db, sid, "r1", lock=True)
            assert run.seq == 0 and run.active_slot == sid
            assert journal.stored_events(db, run) == []
            journal.append(db, run, "run.completed")
        terminal = await anext(stream)
        assert terminal.startswith("event: run.completed\n")
        assert json.loads(terminal.split("data: ")[1])["seq"] == 1
        assert await anext(stream, None) is None

    asyncio.run(consume())
    with factory() as db:
        run = db.get(ChatRun, "r1")
        assert run.active_slot is None and run.seq == 1
        assert [frame.event for frame in journal.stored_events(db, run)] == ["run.completed"]


def test_idle_ping_honors_15s_threshold_and_resets_after_event(chat, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_chat_grants import start

    from semantica_agent.modules.chat import journal
    from semantica_agent.modules.chat.models import ChatRun

    factory, _, _ = start(chat)
    with factory() as db:
        sid = db.get(ChatRun, "r1").session_id
    now = [0.0]
    monkeypatch.setattr(journal, "monotonic", lambda: now[0])

    polls = [0]

    async def fast_sleep(_):
        polls[0] += 1
        if polls[0] == 1:
            now[0] = 10.0  # < 15s: must NOT ping
        elif polls[0] == 2:
            now[0] = 15.0  # == 15s: MUST ping
        elif polls[0] == 3:
            now[0] = 20.0  # Emit real event -> resets last_sent to 20.0
            with factory.begin() as db:
                run = journal.find(db, sid, "r1", lock=True)
                journal.append(db, run, "message.delta", delta="hi")
        elif polls[0] == 4:
            now[0] = 30.0  # 10s since event (< 15s): must NOT ping
        elif polls[0] == 5:
            now[0] = 35.0  # 15s since event: MUST ping again
        else:
            with factory.begin() as db:
                run = journal.find(db, sid, "r1", lock=True)
                journal.append(db, run, "run.completed")

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    request = SimpleNamespace(
        app=chat[0].app,
        state=SimpleNamespace(observation=SimpleNamespace(failed=False)),
        is_disconnected=AsyncMock(return_value=False),
    )
    response = journal.subscribe(request, sid, "r1", "kb_gamma", 0, lambda *_: None)

    async def collect():
        return [(now[0], chunk) async for chunk in response.body_iterator]

    seen = asyncio.run(collect())
    chunks = [chunk for _, chunk in seen]
    assert chunks[0] == ": ping\n\n"
    assert chunks[1].startswith("event: message.delta\n")
    assert chunks[2] == ": ping\n\n"
    assert chunks[3].startswith("event: run.completed\n")
    assert len(chunks) == 4
    assert [t for t, chunk in seen if chunk == ": ping\n\n"] == [15.0, 35.0]


def test_expiry_rechecks_terminal_commit_between_poll_and_lock(chat, monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from test_chat_grants import start

    from semantica_agent.modules.chat import journal
    from semantica_agent.modules.chat.models import ChatRun

    factory, _, _ = start(chat)
    with factory() as db:
        sid = db.get(ChatRun, "r1").session_id
    deadline = datetime.now(UTC) + timedelta(hours=1)

    def finish_before_expiry_check():
        monkeypatch.setattr(journal, "_utc_now", lambda: deadline)
        with factory.begin() as writer:
            journal.append(writer, journal.find(writer, sid, "r1", lock=True), "run.completed")
        return deadline

    monkeypatch.setattr(journal, "_utc_now", finish_before_expiry_check)
    request = SimpleNamespace(app=chat[0].app, state=SimpleNamespace())
    response = journal.subscribe(request, sid, "r1", "kb_gamma", 0, lambda *_: None)

    async def consume():
        return [frame async for frame in response.body_iterator]

    frames = asyncio.run(consume())
    assert len(frames) == 1 and frames[0].startswith("event: run.completed\n")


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
    replay = path + "/runs/" + run["run_id"] + "/events"
    for cursor in range(len(frames) + 1):
        assert events(client.get(replay, params={"after": cursor})) == frames[cursor:]
    assert client.get(replay, params={"after": len(frames) + 1}).status_code == 409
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


def test_word_boundaries_do_not_depend_on_runner_chunks(chat):
    client, pi, path = setup(chat)
    text = "指标 SELECTION 与 updated_at。"

    def answer(req, chunks):
        yield {"type": "ready"}
        yield {"type": "search"}
        for part in chunks:
            yield {"type": "text", "text": part}
        yield {"type": "completed"}

    for i, parts in enumerate(([text], ["指标 SELECT", "ION 与 update", "d_at。"], list(text))):
        pi.stream = lambda req, chunks=parts: answer(req, chunks)
        response = client.post(path + "/messages", json=dict(BODY, client_request_id=str(i)))
        frames = events(response)
        assert "run.completed" in response.text, frames[-1]
        assert "".join(frame.get("delta", "") for frame in frames) == text
        replay = path + "/runs/" + frames[0]["run_id"] + "/events"
        assert events(client.get(replay)) == frames


def test_split_unvalidated_words_never_reach_text():
    from semantica_agent.modules.chat.producer import _AnswerText

    words = "SELECT With insert update delete drop alter create merge truncate ```".split()
    separators = ("", " ", "汉", "`")
    edges = (*separators, "x", "ſ", "_", "a" * 10)
    for word in words:
        for mask in range(1 << (len(word) - 1)):
            cuts = [i for i in range(1, len(word)) if mask & (1 << (i - 1))]
            parts = [word[a:b] for a, b in pairwise([0, *cuts, len(word)])]
            for left, right in product(edges, repeat=2):
                blocked = word == "```" or (left in separators and right in separators)
                answer = _AnswerText()
                emitted = ""
                try:
                    for part in (left, *parts, right):
                        emitted += answer.add(part)
                    emitted += answer.finish()
                except ValueError:
                    assert blocked and word not in emitted
                else:
                    assert not blocked and emitted == left + word + right


@given(
    st.lists(
        st.sampled_from(["SELECT", "ED", "truncate", "x", " ", "ſ", "`", "。", ""]), max_size=16
    ),
    st.integers(1, 12),
)
@example(["nselect`xx", "!"], 10)
def test_chunking_matches_whole_answer(parts, width):
    import re

    from semantica_agent.modules.chat.producer import _AnswerText

    source = "".join(parts)
    answer = _AnswerText()

    def stream():
        for start in range(0, len(source), width):
            yield answer.add(source[start : start + width])
        yield answer.finish()

    if re.search(r"(?i)(?<![a-z0-9_])(?:select|truncate)(?![a-z0-9_])|```", source):
        with pytest.raises(ValueError):
            list(stream())
    else:
        assert "".join(stream()) == source


@given(st.lists(st.sampled_from(["", "foo", "7", "_", " ", "\r", "\n", "汉", "."]), max_size=20))
@example(["foo\n", "bar。"])
@example(["foo", "\n", "", "after", "\n", "final!"])
@example(["foo\n", "\n", "bar\n\n", "word", "\n", ""])
def test_text_deltas_keep_the_journal_word_and_newline_boundaries(parts):
    import re

    from semantica_agent.modules.chat.producer import _AnswerText

    answer = _AnswerText()
    pending = ""
    for text in parts:
        pending += text
        suffix = re.search(r"[a-zA-Z0-9_`]+$", pending)
        end = suffix.start() if suffix else len(pending)
        assert answer.add(text) == pending[:end]
        pending = pending[end:]
    assert answer.finish() == pending


@given(
    st.sampled_from(
        "select with insert update delete drop alter create merge truncate ```".split()
    ),
    st.sampled_from(["", " ", "\n", "\n\n", "\r\n", "。"]),
    st.integers(0, 8),
)
@example("select", "", 0)
@example("select", "\n", 6)
def test_rejected_answer_preserves_the_preceding_committed_prefix(word, separator, cut):
    from semantica_agent.modules.chat.producer import _AnswerText

    answer = _AnswerText()
    assert answer.add("前文foo\n") == "前文"
    with pytest.raises(ValueError):
        assert answer.add(word[:cut]) == ("foo\n" if 0 < cut < len(word) else "")
        assert answer.add("") == ""
        assert answer.add(word[cut:] + separator) == ""
        answer.finish()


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


@pytest.mark.parametrize("earlier", [0, 1, 2])
def test_revocation_after_search_rejects_late_frames(chat, earlier):
    client, pi, path = setup(chat)

    def revoke(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        for _ in range(earlier):
            yield {"type": "text", "text": "已确认。"}
        data(client.patch("/api/v1/projects/kb_gamma", json={"status": "archived"}))
        yield {"type": "text", "text": "不应显示"}
        yield {"type": "completed"}

    pi.stream = revoke
    response = client.post(path + "/messages", json=BODY)
    assert events(response)[-1]["code"] == "ACCESS_REVOKED"
    assert [f["delta"] for f in events(response) if "delta" in f] == ["已确认。"] * earlier
    assert "不应显示" not in response.text


def test_validated_sql_uses_persisted_answer_slot(warehouse):
    from native_query_helpers import chat_path
    from test_build_sources import prepare_warehouse
    from test_join_proofs import JOIN, QUEUE, approved, release
    from test_mcp_metadata import cli
    from test_query_grain import LEFT, SQL

    SQL += " AND d.os_platform_code = 'android'"

    client = warehouse[0]
    state = client.app.state
    path = chat_path(client)
    prepare_warehouse(warehouse)
    digest, proof = approved(client)
    release(warehouse)

    statements = iter([SQL, "SELECT 1"])

    def generate(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "sql", "sql": next(statements)}
        yield {"type": "completed"}

    state.chat_sandbox.stream = generate
    response = client.post(
        path + "/messages",
        json=dict(BODY, content="按安卓端统计 metric:air__ticket_count", dialect="Presto"),
    )
    frames = events(response)
    assert "sql.validated" in response.text, response.text
    assert frames[-1]["answer_mode"] == "semantic_query"
    assert "sql_context" not in frames[-1]
    url = path + "/messages/" + frames[0]["message_id"] + "/revalidate-sql"
    assert data(client.post(url, json=dict(sql=SQL, dialect="Presto")))["valid"]
    vote = path + "/messages/" + frames[0]["message_id"] + "/upvote-ticket"
    from sqlalchemy import select

    from semantica_agent.modules.chat.journal import history
    from semantica_agent.modules.chat.models import ChatEvent
    from semantica_agent.modules.evaluation.models import Ticket

    with warehouse[2].begin() as db:
        event = db.scalar(select(ChatEvent).where(ChatEvent.event == "sql.validated"))
        original = event.payload
        event.payload = {k: v for k, v in original.items() if k != "verification_refs"}
    assert client.post(vote).status_code == 422
    with warehouse[2].begin() as db:
        db.scalar(select(ChatEvent).where(ChatEvent.event == "sql.validated")).payload = original
    receipt = data(client.post(vote))
    assert data(client.get(path))["runs"][0]["ticket"] == receipt
    for field in ("project_id", "message_id", "voter_id"):
        with warehouse[2]() as db:
            setattr(db.get(Ticket, receipt["ticket_id"]), field, "other")
            db.flush()
            (run,) = history(db, frames[0]["session_id"], settings=state.settings)
            assert run.run_id == frames[0]["run_id"] and run.ticket is None
    rejected = client.post(
        path + "/messages",
        json=dict(
            BODY,
            content="按安卓端统计 metric:air__ticket_count",
            dialect="Presto",
            client_request_id="invalid-sql",
        ),
    )
    terminal = events(rejected)[-1]
    assert "取数已阻断" in rejected.text and "sql.validated" not in rejected.text
    assert terminal["answer_mode"] == "semantic_query" and terminal["execution_restricted"]
    assert data(client.get(path))["runs"][-1]["execution_restricted"] is True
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
    assert [item["ticket_id"] for item in read()] == [key]
