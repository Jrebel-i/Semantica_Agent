import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.feedback import Feedback, Mention


def test_missing_evidence_reports_exactly_once(chat, monkeypatch):
    client, pi, path = setup(chat)
    from semantica_agent.modules.mcp import evidence

    search = evidence.search

    def empty(state, actor, ctx, args):
        result, notice = search(state, actor, ctx, args)
        result.update(a_zone_chunks=[], b_zone_tables=[], c_zone_hits=[], ambiguity_candidates=[])
        return result, notice

    monkeypatch.setattr(evidence, "search", empty)
    response = client.post(path + "/messages", json=BODY)
    frames = events(response)
    assert "gap.reported" in response.text and "run.completed" in response.text
    assert "sql.validated" not in response.text and "message.delta" not in response.text
    assert events(client.post(path + "/messages", json=BODY)) == frames
    with create_session_factory(client.app.state.engine)() as db:
        row = db.scalars(select(Feedback)).one()
        assert row.item_id == frames[-2]["gap_id"] and row.trigger_count == 1
        assert row.details["source_kind"] == "web_gap"
        assert row.status == "pending_triage" and not row.details["proposal_id"]
        assert not db.scalars(select(Mention)).one().auto_draft_triggered


@pytest.mark.parametrize(
    "category", ["ACCESS_RESTRICTED", "PHYSICAL_DRIFT", "MAPPING_UNAVAILABLE", "TECHNICAL_FAILURE"]
)
def test_non_gap_stops_never_register_feedback(chat, monkeypatch, category):
    from semantica_agent.modules.chat import choices

    client, _, path = setup(chat)
    monkeypatch.setattr(
        choices,
        "assess",
        lambda *a, **kw: choices.Decision(
            category=category, reason="无法核验", can_generate_sql=False
        ),
    )
    response = client.post(path + "/messages", json=BODY)
    assert events(response)[-1]["execution_restricted"]
    assert "无法核验" in response.text and "gap.reported" not in response.text
    with create_session_factory(client.app.state.engine)() as db:
        assert db.scalar(select(Feedback)) is None


def test_restricted_table_metadata_does_not_register_gap(warehouse, monkeypatch):
    from native_query_helpers import GMV, TABLES, ambiguous, chat_path

    from semantica_agent.modules.mcp import evidence

    client = warehouse[0]
    path = chat_path(client)
    ambiguous(warehouse)
    search = evidence.search

    def restricted(state, actor, ctx, args):
        result, notice = search(state, actor, ctx, args)
        result.update(a_zone_chunks=[], b_zone_tables=[], c_zone_hits=[], ambiguity_candidates=[])
        return result, notice

    monkeypatch.setattr(evidence, "search", restricted)
    body = dict(BODY, content=f"查询 {TABLES[GMV]} 有哪些字段", dialect="Doris")
    response = client.post(path + "/messages", json=body)
    assert "gap.reported" not in response.text and events(response)[-1]["execution_restricted"]
    with warehouse[2]() as db:
        assert db.scalar(select(Feedback)) is None


@pytest.fixture
def paused(chat, monkeypatch, request):
    client, pi, path = setup(chat)
    from semantica_agent.modules.chat import choices

    def decide(state, ctx, result, kind, question, *, dialect=None):
        a = result["a_zone_chunks"][0]
        ref = a["file_path"] + "#" + a["line_range"]
        return choices.Decision(
            reason=None,
            question="口径？",
            options=[
                dict(
                    key=key,
                    title=title,
                    description=title + "的口径",
                    evidence_ref=ref,
                    selected_refs=[],
                    can_generate_sql=False,
                )
                for key, title in (("ticket", "出票"), ("main", "主飞"))
            ],
        )

    def stream(req):
        pi.requests.append(req)
        yield dict(type="ready")
        answer = yield dict(type="search")
        assert len(answer["a_zone_chunks"]) == 1
        assert not answer["similar_tickets"]
        yield dict(type="text", text="选定答复")
        yield dict(type="completed")

    pi.stream = stream
    monkeypatch.setattr(choices, "assess", decide)
    body = BODY
    if getattr(request, "param", False):
        from test_chat_context import SKILLS, upload

        draft = data(upload(client, path))
        sid = data(client.post(SKILLS, json=dict(name="scope", content="本轮专用")))["skill_id"]
        body = dict(BODY, attachments=[draft["attachment_id"]], active_personal_skill_ids=[sid])
    response = client.post(path + "/messages", json=body)
    frames = events(response)
    if body.get("attachments"):
        assert frames[0]["attachments"] == [draft]
        assert frames[0]["skills"] == [dict(skill_id=sid, name="scope", version=1)]
    assert "hitl.clarification" in response.text
    cid = frames[-1]["clarification_id"]
    url = path + "/clarifications/" + cid
    return client, pi, path, url, frames


@pytest.mark.parametrize("paused", [False, True], indirect=True, ids=("plain", "with-files"))
def test_plan_before_resume_and_idempotent_delivery(paused):
    client, pi, path, url, frames = paused
    assert data(client.get(path))["runs"][0]["status"] == "clarifying"
    assert (
        client.post(path + "/messages", json=dict(BODY, client_request_id="new")).status_code == 409
    )

    def resolve(key, rev):
        return client.post(
            url + "/resolve", json=dict(selected_option_key=key, expected_revision=rev)
        )

    assert resolve("unknown", 0).status_code == 422
    one = events(resolve("ticket", 0))
    assert events(resolve("ticket", 0)) == one and one[-1]["revision"] == 1
    assert resolve("main", 0).status_code == 409
    two = events(resolve("main", 1))
    assert two[-1]["revision"] == 2 and "主飞" in two[-1]["summary"]

    @settings(max_examples=6, deadline=None)
    @given(st.sampled_from([0, 1]) | st.integers(3, 2**31))
    @example(1)
    def stale(rev):
        assert client.post(url + "/continue", json=dict(expected_revision=rev)).status_code == 409
        assert events(resolve("main", 2)) == two
        assert len(pi.requests) == 1

    stale()
    if pi.requests[0].skills:
        from test_chat_context import SKILLS

        skill = SKILLS + "/" + pi.requests[0].skills[0]["skill_id"]
        data(client.patch(skill, json=dict(enabled=False)))
        assert client.post(url + "/continue", json=dict(expected_revision=2)).status_code == 404
        assert len(pi.requests) == 1
        data(client.patch(skill, json=dict(enabled=True)))
    response = client.post(url + "/continue", json=dict(expected_revision=2))
    assert "run.completed" in response.text and "sql.validated" not in response.text
    assert events(response) == events(
        client.post(url + "/continue", json=dict(expected_revision=2))
    )
    row = data(client.get(path))["runs"][0]
    assert row["resolved_clarification"] and row["status"] == "completed"
    assert [e["data"] for e in row["events"]] == events(response)
    assert events(response)[: len(frames)] == frames
    assert len(pi.requests) == 2 and pi.requests[0].model_token != pi.requests[1].model_token
    assert pi.requests[0].attachments == pi.requests[1].attachments
    assert pi.requests[0].skills == pi.requests[1].skills


def test_freeze_hides_completed_document_choice_on_replay_history_and_share(paused):
    from test_zone_a_policy import API, change, execute

    client, _, path, url, frames = paused
    choice = dict(selected_option_key="ticket", expected_revision=0)
    events(client.post(url + "/resolve", json=choice))
    events(client.post(url + "/continue", json=dict(expected_revision=1)))
    message = dict(message_id=frames[0]["message_id"])
    before = data(client.post(path + "/share-preview", json=message))
    assert "出票" in before["answer_summary"]
    share = dict(message, preview_digest=before["preview_digest"], expires_days=7)
    created = data(client.patch(path, json={"share": share}))
    link = "/api/v1/chat/shares/" + created["shares"][0]["share_id"]
    config = {key: BODY[key] for key in ("agent_runner", "model_id")}
    clone = data(client.post(link + "/clone", json=config))
    assert "出票" in clone["shared_summary"]["answer_summary"]
    private = "/api/v1/chat/sessions/" + clone["session_id"]
    ref = frames[-1]["options"][0]["evidence_ref"]
    api = API.replace("proj_kb", "kb_gamma")
    job = data(client.post(api, json=change(data(client.get(api)))))
    execute(client, job["job_id"])

    replay = path + "/runs/" + frames[0]["run_id"] + "/events"
    history = data(client.get(path))["runs"][0]
    tail = events(client.get(replay + "?after=4"))
    for projection in (history, events(client.get(replay)), tail):
        assert ref not in str(projection)
        assert "出票" not in str(projection) and "主飞" not in str(projection)
    assert not any(event["data"].get("citations") for event in history["events"])
    assert client.post(path + "/share-preview", json=message).status_code == 422
    assert client.get(link).status_code == 404
    assert client.post(link + "/clone", json=config).status_code == 404
    assert data(client.get(path))["shares"] == []
    assert data(client.get(private))["shared_summary"] is None
    assert data(client.patch(private, json={"title": "副本"}))["shared_summary"] is None
    listing = data(client.get("/api/v1/chat/sessions?project_id=kb_gamma"))["items"]
    listed = next(s for s in listing if s["session_id"] == clone["session_id"])
    assert listed["shared_summary"] is None
    assert data(client.delete(private))["shared_summary"] is None


def test_cannot_resume_cancelled_or_wrong_scope(paused):
    client, pi, path, url, frames = paused
    body = dict(selected_option_key="ticket", expected_revision=0)
    assert client.post(url + "/resolve?project_id=dw_alpha", json=body).status_code == 404
    data(client.post(path + "/stop", json=dict(run_id=frames[0]["run_id"])))
    assert client.post(url + "/resolve", json=body).status_code == 409
    assert data(client.get(path))["runs"][0]["status"] == "cancelled"


def test_published_choices_limit_sql_and_drift_keeps_prior_share_visible(warehouse):
    from native_query_helpers import GMV, OTHER, QUESTION, ambiguous, chat_path, sql
    from warehouse_build_helpers import _next

    from semantica_agent.modules.chat.models import ChatEvent
    from semantica_agent.modules.query.plans import QueryPlan

    client, gateway, factory, _ = warehouse
    state = client.app.state
    path = chat_path(client)
    ambiguous(warehouse)
    fields = [GMV, OTHER]
    seen = []

    def stream(req):
        yield {"type": "ready"}
        context = yield {"type": "search"}
        seen.append(context)
        if context["answer_mode"] == "explanation_only":
            assert not context["can_generate_sql"] and "sql_context" not in context
            yield {"type": "text", "text": "仅说明出票成交额口径"}
            yield {"type": "completed"}
            return
        field = fields[len(seen) - 1]
        assert context["selected_meaning"]["evidence_ref"] == field
        assert not context["ambiguity_candidates"]
        yield {
            "type": "sql",
            "sql": sql(field),
        }
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    for index, field in enumerate(fields):
        response = client.post(
            path + "/messages",
            json=dict(
                BODY,
                client_request_id=str(index),
                content=QUESTION,
                dialect="Doris",
            ),
        )
        frame = events(response)[-1]
        assert "hitl.clarification" in response.text, response.text[-800:]
        assert {o["key"] for o in frame["options"]} == set(fields)
        url = path + "/clarifications/" + frame["clarification_id"]
        plan = events(
            client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key=field))
        )
        assert plan[-1]["can_generate_sql"] and field == plan[-1]["selected_option_key"]
        response = client.post(url + "/continue", json=dict(expected_revision=1))
        assert "sql.validated" in response.text and "run.completed" in response.text, response.text[
            -500:
        ]
        mixed = sql(fields[1 - index])
        edit = path + "/messages/" + frame["message_id"] + "/revalidate-sql"
        assert client.post(edit, json=dict(dialect="Doris", sql=mixed)).status_code == 422
        assert (
            client.post(
                url + "/resolve",
                json=dict(expected_revision=1, selected_option_key=fields[1 - index]),
            ).status_code
            == 409
        )
    with factory() as db:
        plans = db.scalars(select(QueryPlan)).all()
        assert len(plans) == 2 and plans[0].selected_refs != plans[1].selected_refs
    # The same two candidates are visible before selection. Only the second carries a limit.
    with factory.begin() as db:
        for event in db.scalars(select(ChatEvent).where(ChatEvent.event == "tool.result")):
            event.payload = dict(
                event.payload,
                citations=[
                    dict(c, limitations=["分母为零"]) if c["ref"] == OTHER else c
                    for c in event.payload.get("citations", [])
                ],
            )
    rows = data(client.get(path))["runs"]
    assert (
        "出票" in rows[0]["resolved_clarification"] and "主飞" in rows[1]["resolved_clarification"]
    )
    previews = []
    for row, label in zip(rows, ("出票", "主飞"), strict=True):
        preview = data(client.post(path + "/share-preview", json={"message_id": row["message_id"]}))
        assert label in preview["answer_summary"] and "SELECT" not in preview["answer_summary"]
        assert ("分母为零" in preview["answer_summary"]) == (label == "主飞")
        previews.append(
            dict(
                message_id=row["message_id"],
                preview_digest=preview["preview_digest"],
                expires_days=7,
            )
        )
    before_drift = data(client.patch(path, json={"share": previews[0]}))["shares"][0]
    link = "/api/v1/chat/shares/" + before_drift["share_id"]
    next(row for row in gateway.tables_rows if row["column_name"] == "paid_cny")["column_name"] = (
        "refund_new"
    )
    _next(warehouse)
    assert data(client.get(link)) == before_drift
    shared = client.patch(path, json={"share": previews[0]})
    assert shared.is_success, shared.text
    assert data(client.get(path))["shares"]
    response = client.post(
        path + "/messages",
        json=dict(
            BODY, client_request_id="isolation", content="统计一月出票成交额", dialect="Doris"
        ),
    )
    assert "run.completed" in response.text and "B-C 对齐工作台" in response.text
    assert "gap.reported" not in response.text and "仅说明出票成交额口径" in response.text
    assert (
        "sql.validated" not in response.text
        and "hitl.clarification" not in response.text
        and len(seen) == 3
    )


@pytest.mark.parametrize("delay", [0, 1])
def test_expiry_frees_slot_and_abandoned_plan_cannot_restart(paused, monkeypatch, delay):
    from datetime import timedelta

    from semantica_agent.modules.chat import clarifications, journal
    from semantica_agent.modules.chat.models import ChatRun
    from semantica_agent.modules.iam.usecases import _utc_now

    client, pi, path, url, frames = paused
    events(
        client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key="main"))
    )
    now = _utc_now()
    for module in (clarifications, journal):
        monkeypatch.setattr(module, "_utc_now", lambda: now)
    with create_session_factory(client.app.state.engine).begin() as db:
        db.get(ChatRun, frames[0]["run_id"]).expires_at = now - timedelta(seconds=delay)
    assert client.post(url + "/continue", json=dict(expected_revision=1)).status_code == 409
    assert data(client.get(path))["runs"][0]["status"] == "failed"
    assert len(pi.requests) == 1
    events(client.post(path + "/messages", json=dict(BODY, client_request_id="replacement")))
    assert len(pi.requests) == 2


def test_changed_release_requires_new_question(paused):
    from test_chat_runs import publish

    client, pi, path, url, _ = paused
    events(
        client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key="main"))
    )
    publish(client, client.app.state.settings, "修订口径")
    assert client.post(url + "/continue", json=dict(expected_revision=1)).status_code == 409
    assert len(pi.requests) == 1
    assert data(client.get(path))["runs"][0]["events"][-1]["event"] == "plan.proposed"


def test_scoped_document_prompt_excludes_rejected_source_and_examples():
    from semantica_agent.modules.chat import choices, clarifications

    result = dict(
        a_zone_chunks=[
            dict(file_path=f"quick_base/{key}.md", line_range="L1-L4") for key in ("air", "hotel")
        ],
        c_zone_hits=[],
        b_zone_tables=[],
        similar_tickets=[dict(answer="过期回答")],
    )
    options = [
        dict(
            key=key,
            title=key,
            description="定义",
            evidence_ref=f"quick_base/{key}.md#L1-L4",
            selected_refs=[],
            can_generate_sql=False,
        )
        for key in ("air", "hotel")
    ]
    decision = choices.Decision(options=options)
    clarifications.scope_answer(result, decision, dict(selected="air", options=options))
    assert (
        len(result["a_zone_chunks"]) == 1
        and result["a_zone_chunks"][0]["file_path"] == "quick_base/air.md"
    )
    assert not result["similar_tickets"] and not decision.can_generate_sql
