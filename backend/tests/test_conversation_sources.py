"""Exercise real chat, correction and ticket boundaries without external services."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_chat_clarifications import paused as paused
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data

from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.distillation.conversations import collect, still_valid
from semantica_agent.modules.distillation.feedback import Mention
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now


def scope(db):
    run = db.scalar(select(ChatRun))
    return dict(uid=run.user_id, pid=run.project_id, release_id=run.release_id)


def window():
    now = _utc_now()
    return dict(start=now - timedelta(days=1), end=now + timedelta(seconds=1), limit=10)


def correction(client, path, message, reason="口径范围不明确"):
    return data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=message, reason=reason, expected_definition="有效订单需已出票且非测试单"
            ),
        )
    )


def test_only_the_owners_explicit_correction_and_its_event_time_reach_review(chat):
    client, _, path = setup(chat)
    mid = events(client.post(path + "/messages", json=dict(BODY, content="有效订单")))[0][
        "message_id"
    ]
    with Session(client.app.state.engine) as db:
        owner = scope(db)
        assert collect(db, **owner, **window()) == []
    receipt = correction(client, path, mid)
    with Session(client.app.state.engine) as db:
        when = _as_utc(db.scalar(select(Mention.created_at)))
        bounds = dict(start=when, end=when + timedelta(seconds=1), limit=1)
        (clue,) = collect(db, **owner, **bounds)
        assert clue.kind == "correction" and clue.source_ref == "correction:" + mid
        assert clue.question == "有效订单" and clue.reason == "口径范围不明确"
        assert clue.terms == ["有效订单"] and receipt["item_id"] in clue.references
        assert "已出票" not in str(clue)
        mention = db.scalar(select(Mention))
        mention.fields = dict(mention.fields, target_entity_ref="concept:order")
        db.flush()
        assert collect(db, **owner, **bounds)[0].target == "concept:order"
        assert still_valid(db, **owner, source_ref=clue.source_ref)
        assert collect(db, **owner, **dict(bounds, start=when - timedelta(days=1), end=when)) == []
        for other in [dict(uid="other"), dict(pid="other"), dict(release_id="old")]:
            assert collect(db, **(owner | other), **bounds) == []
            assert not still_valid(db, **(owner | other), source_ref=clue.source_ref)


def test_project_ticket_requires_live_approval_and_explicit_evolution_transfer(chat):
    from test_tickets import ROOT, prepare

    from semantica_agent.modules.evaluation.models import Transfer

    client, path, vote = prepare(chat)
    engine = client.app.state.engine
    ticket = data(client.post(vote))["ticket_id"]
    url = ROOT + "/" + ticket
    data(client.post(url + "/approve"))
    with Session(engine) as db:
        peer = dict(scope(db), uid="peer")
        assert not collect(db, **peer, **window())
    row = data(client.post(url + "/send-to-evolution"))
    with Session(engine) as db:
        when = _as_utc(db.scalar(select(Transfer.created_at)))
        bounds = dict(start=when, end=when + timedelta(seconds=1), limit=1)
        (clue,) = collect(db, **peer, **bounds)
        assert clue.kind == "ticket" and ticket in clue.references
        assert row["question"] == clue.question and "已出票" not in str(clue)
        assert still_valid(db, **peer, source_ref=clue.source_ref)
    data(client.delete(url))
    with Session(engine) as db:
        assert not collect(db, **peer, **bounds)
        assert not still_valid(db, **peer, source_ref=clue.source_ref)


def test_completed_private_choice_is_only_a_search_hint_and_disappears_on_deletion(paused):
    client, _, path, url, _ = paused
    engine = client.app.state.engine
    data_or_stream = client.post(
        url + "/resolve", json={"selected_option_key": "main", "expected_revision": 0}
    )
    assert "plan.proposed" in data_or_stream.text
    with Session(engine) as db:
        owner = scope(db)
        assert not collect(db, **owner, **window())
    assert "run.completed" in client.post(url + "/continue", json={"expected_revision": 1}).text
    with Session(engine) as db:
        (clue,) = collect(db, **owner, **window())
        assert clue.kind == "clarification" and clue.terms == ["主飞"]
        assert "检索" in clue.reason and "订单口径" not in str(clue)
        assert "选定答复" not in str(clue) and "主飞的口径" not in str(clue)
        assert not collect(db, **dict(owner, uid="other"), **window())
        assert still_valid(db, **owner, source_ref=clue.source_ref)
    data(client.delete(path))
    with Session(engine) as db:
        assert not still_valid(db, **owner, source_ref=clue.source_ref)


def test_recheck_rejects_unsafe_fields_evaluation_and_a_replaced_release(chat):
    from semantica_agent.modules.builds.models import CurrentRelease

    client, _, path = setup(chat)
    mid = events(client.post(path + "/messages", json=BODY))[0]["message_id"]
    correction(client, path, mid, reason="需要联系 owner@example.org 复核")
    with Session(client.app.state.engine) as db:
        owner = scope(db)

        def scan():
            return collect(db, **owner, **window())

        (clue,) = scan()
        assert "owner" not in str(clue) and "已脱敏" in clue.reason

        def rejected():
            assert not scan()
            assert not still_valid(db, **owner, source_ref=clue.source_ref)

        mention = db.scalar(select(Mention))
        fields = mention.fields
        for unsafe in ("请确认附件内容", "SELECT hidden FROM records", "结果行 明细"):
            mention.fields = dict(fields, reason=unsafe)
            rejected()
        mention.fields = fields
        assert scan() == [clue]
        run = db.scalar(select(ChatRun))
        run.is_evaluation = True
        rejected()
        run.is_evaluation = False
        run.status = "failed"
        rejected()
        run.status = "completed"
        assert scan() == [clue]
        db.delete(db.get(CurrentRelease, owner["pid"]))
        rejected()


def test_one_message_is_not_counted_twice_and_scanning_can_advance(chat):
    from test_tickets import ROOT

    client, _, path = setup(chat)
    ids = []
    for index in range(2):
        mid = events(
            client.post(path + "/messages", json=dict(BODY, client_request_id=str(index)))
        )[0]["message_id"]
        ids.append(mid)
        correction(client, path, mid)
    vote = data(client.post(path + "/messages/" + mid + "/upvote-ticket"))
    url = ROOT + "/" + vote["ticket_id"]
    data(client.post(url + "/approve"))
    data(client.post(url + "/send-to-evolution"))
    with Session(client.app.state.engine) as db:
        owner = scope(db)
        clues = collect(db, **owner, **window())
        assert len(clues) == 2
        assert [c.source_ref for c in clues] == ["ticket:" + ids[1], "correction:" + ids[0]]
        bounds = dict(window(), limit=1)
        assert collect(db, **owner, **bounds) == clues[:1]
        assert collect(db, **owner, **bounds, exclude_messages={ids[1]}) == clues[1:]
