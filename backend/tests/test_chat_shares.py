"""A shared snapshot is separate from the source and from the reader's private copy."""

import secrets

from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events, setup
from test_chat_sessions import API, data
from test_chat_sessions import chat as chat
from test_personal_model_pool import SYNC

BASE = "/api/v1/chat/shares/"
QUESTION = "有效订单如何界定？"
ANSWER = "以出票和测试标识为准。"


def prepare(chat):
    client, pi, path = setup(chat)
    first = events(client.post(path + "/messages", json=BODY))[0]
    share = dict(
        message_id=first["message_id"],
        expires_days=7,
        question_summary=QUESTION,
        answer_summary=ANSWER,
    )
    return client, path, share


def publish(client, path, share):
    created = data(client.patch(path, json={"share": share}))
    return BASE + created["shares"][0]["share_id"]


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
    assert client.get(private, headers=owner).status_code == 404
    data(client.delete(url, headers=owner))
    assert client.post(clone, json=config).status_code == 404
    assert data(client.get(private)) == copy

    def check_copy(req):
        assert req.user_id == "peer" and not req.attachments and not req.skills
        yield {"type": "ready"}
        hit = yield {"type": "search"}
        assert hit["shared_summary"] == copy["shared_summary"] and hit["a_zone_chunks"]
        yield {"type": "text", "text": "本人新回复"}
        yield {"type": "completed"}

    client.app.state.chat_sandbox.stream = check_copy
    assert events(client.post(private + "/messages", json=BODY))[-2]["delta"] == "本人新回复"


def test_reject_unsafe_or_unfinished_snapshot(chat):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat.models import ChatRun

    client, path, share = prepare(chat)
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
    assert not data(client.get(path))["shares"]


def test_expired_and_disabled_owner(chat, monkeypatch):
    from datetime import datetime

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
    with monkeypatch.context() as context:
        context.setattr(shares, "_utc_now", lambda: expiry)
        assert not data(client.get(path))["shares"]
        assert client.get(url, headers=peer).status_code == 404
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
