"""Real, private chat operations feed separately governed ticket snapshots."""

import pytest
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data

ROOT = "/api/v1/tickets/kb_gamma"


def prepare(chat):
    client, _, path = setup(chat)
    first = events(client.post(path + "/messages", json=BODY))[0]
    vote = path + "/messages/" + first["message_id"] + "/upvote-ticket"
    return client, path, vote


@pytest.mark.parametrize("topics", [("settlement",), ("b", "a"), ("a", "b", "a")])
def test_ticket_preserves_legacy_topic_without_guessing_anchor(chat, topics):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat.models import ChatEvent, ChatRun

    client, _, vote = prepare(chat)
    refs = [f"knowledge:air__{name}" for name in topics]
    with Session(client.app.state.engine) as db, db.begin():
        event = db.scalar(select(ChatEvent).filter_by(event="tool.result"))
        run = db.get(ChatRun, event.run_id)
        event.payload = dict(
            event.payload,
            citations=[dict(ref=ref, zone="C", release_id=run.release_id) for ref in refs],
        )
    key = data(client.post(vote))["ticket_id"]
    row = next(t for t in data(client.get(ROOT))["items"] if t["ticket_id"] == key)
    assert row["references"] == sorted(set(refs))


def test_review_owns_recall_and_transfers_are_independent(chat):
    client, path, vote = prepare(chat)
    other = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    outsider = _seed_user(chat[1], user_id="stranger", username="stranger", role_id="user")
    assert client.post(vote, headers=other).status_code == 404
    receipt = data(client.post(vote))
    assert receipt == data(client.post(vote)) == data(client.get(path))["runs"][0]["ticket"]
    assert receipt["status"] == "pending"
    key = receipt["ticket_id"]
    url = ROOT + "/" + key
    assert client.get(ROOT, headers=outsider).status_code == 403
    assert client.post(url + "/approve", headers=outsider).status_code == 403
    assert client.post(url.replace("kb_gamma", "dw_alpha") + "/approve").status_code == 404
    item = data(client.get(ROOT))["items"][0]
    assert item["references"] and not item["verified_sql"] and not item["tables"]
    assert item["question"] == BODY["content"] and "已出票" not in str(item)
    assert not data(client.get(ROOT + "?keyword=missing"))["items"]
    assert client.post(url + "/promote-to-eval").status_code == 409
    assert data(client.post(url + "/approve"))["status"] == "approved"
    case = data(client.post(url + "/promote-to-eval"))
    assert case["case_id"] and not case["evolution_id"]
    assert data(client.post(url + "/promote-to-eval")) == case
    sent = data(client.post(url + "/send-to-evolution"))
    assert sent["evolution_id"] and sent["case_id"] == case["case_id"]
    assert data(client.get(ROOT + "?status=in_eval"))["items"] == [sent]
    assert data(client.delete(url))["status"] == "removed"
    assert client.post(url + "/approve").status_code == 409
    assert client.post(vote).status_code == 409
    data(client.delete(path))
    assert data(client.get(ROOT + "?status=removed"))["total"] == 1


def test_ineligible_and_auditor_boundary(chat):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat.models import ChatEvent, ChatRun
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import ProjectMember

    client, path, vote = prepare(chat)
    engine = client.app.state.engine
    for status, evaluation, clarify in (
        ("failed", False, False),
        ("completed", True, False),
        ("completed", False, True),
    ):
        with Session(engine) as db, db.begin():
            run = db.scalar(select(ChatRun))
            run.status = status
            run_id = run.run_id
            run.is_evaluation = evaluation
            if clarify:
                db.scalar(
                    select(ChatEvent).where(ChatEvent.event == "message.delta").limit(1)
                ).event = "hitl.clarification"
        assert client.post(vote).status_code == 422
        if evaluation:
            assert not data(client.get(path))["runs"]
            assert client.get(path + "/runs/" + run_id + "/events").status_code == 404
    assert data(client.get(ROOT))["total"] == 0
    auditor = _seed_user(chat[1], user_id="eval", username="eval", role_id="eval_auditor")
    with Session(engine) as db, db.begin():
        db.scalar(select(ChatRun)).resolved_clarification = "按出票时间"
        db.add(
            ProjectMember(
                project_id="kb_gamma",
                user_id="eval",
                role_id="eval_auditor",
                created_at=_utc_now(),
                updated_at=_utc_now(),
            )
        )
    url = ROOT + "/" + data(client.post(vote))["ticket_id"]
    assert data(client.post(url + "/approve", headers=auditor))["clarification"] == "按出票时间"
    assert client.post(url + "/send-to-evolution", headers=auditor).status_code == 403
    assert not data(client.get(ROOT))["items"][0]["evolution_id"]
