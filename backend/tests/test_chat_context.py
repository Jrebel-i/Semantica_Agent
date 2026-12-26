"""Owner-scoped drafts and a frozen, single-turn runtime context."""

import base64
from itertools import permutations

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events, setup
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat

SKILLS = "/api/v1/me/skills"


def upload(client, path, name="notes.txt", value=b"private memo"):
    return client.post(path + "/attachments", files={"file": (name, value)})


@given(st.text(max_size=128))
@example("\ufeff\u3000")
@example("订单,备注\r\n1,\t已出票")
def test_text_validation_preserves_bytes_and_only_allows_whitelisted_controls(text):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.chat.attachments import validated

    content = text.encode()
    decoded = text.removeprefix("\ufeff")
    if not decoded.strip() or any(ord(c) < 32 and c not in "\t\r\n" for c in decoded):
        with pytest.raises(AppError):
            validated("orders.csv", content)
    else:
        assert validated("orders.csv", content) == ("text/csv", content)


def test_draft_access_and_removal_are_scoped_to_owner_and_session(chat):
    client, settings = chat
    path = API + "/" + data(client.post(API, json=KB))["session_id"]
    other = API + "/" + data(client.post(API, json=KB))["session_id"]
    intruder = _seed_user(settings, user_id="other", username="other", role_id="admin")
    draft = data(upload(client, path))
    collection = path + "/attachments"
    aid = draft["attachment_id"]
    assert draft["size_bytes"] == 12 and draft["media_type"] == "text/plain"
    assert data(client.get(collection))["items"] == [draft]
    assert not data(client.get(other + "/attachments"))["items"]
    assert client.get(collection, headers=intruder).status_code == 404
    assert client.delete(other + "/attachments/" + aid).status_code == 404
    assert client.delete(collection + "/" + aid, headers=intruder).status_code == 404
    assert client.get(collection + "?project_id=dw_alpha").status_code == 404
    assert data(client.delete(collection + "/" + aid)) == draft
    assert not data(client.get(collection))["items"]
    assert client.delete(collection + "/" + aid).status_code == 404


def test_filename_format_and_cumulative_limits(chat):
    client, _ = chat
    path = API + "/" + data(client.post(API, json=KB))["session_id"]
    for name, body in [
        ("../a.txt", b"x"),
        ("invalid.md", b"\xff"),
        ("a.csv", b"\0"),
        ("a.md", b" "),
        ("x.txt", b"x" * 262145),
        ("x.png", b"abc"),
        ("x.txt", b""),
        ("x.py", b"abcd"),
    ]:
        assert not upload(client, path, name, body).is_success
    data(upload(client, path, "a.csv", b"a" * 262144))
    data(upload(client, path, "b.md", b"b" * 262144))
    assert upload(client, path).status_code == 413
    assert len(data(client.get(path + "/attachments"))["items"]) == 2
    data(client.delete(path))
    assert client.get(path + "/attachments").status_code == 404


def test_single_turn_consumption_and_same_name_skill_isolation(chat):
    client, pi, path = setup(chat)
    other = _seed_user(chat[1], user_id="other", username="other", role_id="admin")
    alice = data(client.post(SKILLS, json=dict(name="helper", content="Alice private")))
    bob = data(client.post(SKILLS, json=dict(name="helper", content="Bob private"), headers=other))
    draft = data(upload(client, path))

    def send(skill, **changes):
        body = dict(
            BODY,
            attachments=[draft["attachment_id"]],
            active_personal_skill_ids=[skill["skill_id"]],
        )
        return client.post(path + "/messages", json=body | changes)

    assert send(bob).status_code == 404
    for order in permutations([alice["skill_id"], bob["skill_id"]]):
        assert send(alice, active_personal_skill_ids=order).status_code == 404
        assert data(client.get(path + "/attachments"))["items"] == [draft]
    assert not send(alice, attachments=[draft["attachment_id"]] * 2).is_success
    assert not pi.requests
    data(client.patch(SKILLS + "/" + alice["skill_id"], json=dict(enabled=False)))
    assert not send(alice).is_success
    data(client.patch(SKILLS + "/" + alice["skill_id"], json=dict(enabled=True)))
    assert data(client.get(path + "/attachments"))["items"] == [draft]
    response = send(alice)
    ready = events(response)[0]
    assert ready["skills"] == [dict(name="helper", version=1, skill_id=alice["skill_id"])]
    assert ready["attachments"] == [draft]
    assert pi.requests[0].skills[0]["files"] == {"SKILL.md": "Alice private"}
    assert base64.b64decode(pi.requests[0].attachments[0]["content_b64"]) == b"private memo"
    data(client.patch(SKILLS + "/" + alice["skill_id"], json=dict(content="Alice v2")))
    assert events(send(alice))[0] == ready and len(pi.requests) == 1
    assert not data(client.get(path + "/attachments"))["items"]
    assert send(alice, client_request_id="stale").status_code == 404
    assert events(client.post(path + "/messages", json=dict(BODY, client_request_id="next")))
    assert not pi.requests[1].skills and not pi.requests[1].attachments
    for private in ["Alice private", "Bob private", "private memo"]:
        assert private not in response.text + client.get(path).text + repr(pi.requests[0])


def test_vision_rechecked_on_send_keeps_incompatible_draft(chat):
    from semantica_agent.modules.operations.probing import ModelProbeResult

    client, pi, path = setup(chat)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    for corrupt in (png[:-1], png + b"tail", png[:40] + b"xxxx" + png[44:]):
        assert not upload(client, path, "bad.png", corrupt).is_success
    file = data(upload(client, path, "plot.png", png))
    body = dict(BODY, attachments=[file["attachment_id"]])
    assert client.post(path + "/messages", json=body).status_code == 422
    assert not pi.requests
    client.app.state.model_capability_prober.next_result = ModelProbeResult(
        vision_status="supported",
        thinking_status="unknown",
        thinking_levels=[],
        probe_status="partial",
        latency_ms=1,
        diagnostic="unavailable",
    )
    data(
        client.post(
            "/api/v1/admin/litellm/models/qwen3-coder-plus/probe",
            json={"explicit_authorized": True},
        )
    )
    assert events(client.post(path + "/messages", json=body))[0]["attachments"] == [file]


def test_auxiliary_skill_files_never_use_a_truncated_preview(chat):
    from test_workspace import _build_skill_zip

    client, pi, path = setup(chat)
    files = {f"ref-{n}.md": "x" * n + "完整规则" for n in (4097, 4300, 8192)}
    archive = _build_skill_zip(
        [
            ("analysis/SKILL.md", b"---\nname: analysis\n---\ncontext", False),
            *((f"analysis/{name}", text.encode(), False) for name, text in files.items()),
        ]
    )
    skill = data(
        client.post(
            SKILLS + "/upload", files={"files": ("analysis.zip", archive, "application/zip")}
        )
    )["skill"]
    assert "完整规则" not in str(skill)
    response = client.post(
        path + "/messages", json=dict(BODY, active_personal_skill_ids=[skill["skill_id"]])
    )
    assert events(response)[0]["skills"][0]["version"] == 1
    assert files.items() <= pi.requests[0].skills[0]["files"].items()
    assert "完整规则" not in response.text


def test_pending_limit_and_cleanup_on_session_delete(chat):
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat.attachments import Draft

    client, _ = chat
    path = API + "/" + data(client.post(API, json=KB))["session_id"]
    for _ in range(5):
        data(upload(client, path))
    assert upload(client, path).status_code == 413
    data(client.delete(path))
    with Session(client.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(Draft)) == 0


def test_file_route_rejects_multiple_parts_and_illegal_disk_names(chat):
    client, _ = chat
    path = API + "/" + data(client.post(API, json=KB))["session_id"]
    parts = [("file", ("a.txt", b"a")), ("file", ("b.txt", b"b"))]
    assert client.post(path + "/attachments", files=parts).status_code == 422
    assert upload(client, path, "名" * 90 + ".txt").status_code == 422
    assert upload(client, path, "a:b.md").status_code == 422
    assert not data(client.get(path + "/attachments"))["items"]


def test_version_conflict_preserves_draft_before_run(chat):
    client, pi, path = setup(chat)
    skill = data(client.post(SKILLS, json=dict(name="helper", content="v1")))
    key = skill["skill_id"]
    draft = data(upload(client, path))
    data(client.patch(SKILLS + "/" + key, json=dict(content="v2")))
    body = dict(
        BODY,
        active_personal_skill_ids=[key],
        active_personal_skill_versions={key: 1},
        attachments=[draft["attachment_id"]],
    )
    stale = client.post(path + "/messages", json=body)
    assert stale.status_code == 409 and stale.json()["code"] == "CHAT_SKILL_CHANGED"
    assert not pi.requests and data(client.get(path + "/attachments"))["items"] == [draft]
    body["active_personal_skill_versions"][key] = 2
    ready = events(client.post(path + "/messages", json=body))[0]
    assert ready["skills"][0]["version"] == 2
    assert data(client.get(path))["runs"][0]["client_request_id"] == BODY["client_request_id"]


def test_skill_map_order_does_not_change_a_replayed_turn(chat):
    from hashlib import sha256

    from sqlalchemy.orm import Session

    from semantica_agent.modules.chat.models import ChatRun, SendMessage

    client, pi, path = setup(chat)
    ids = [
        data(client.post(SKILLS, json=dict(name=name, content=name)))["skill_id"]
        for name in ("alpha", "bravo", "charlie")
    ]
    draft = data(upload(client, path))
    body = dict(BODY, active_personal_skill_ids=ids, attachments=[draft["attachment_id"]])

    def send(versions):
        payload = dict(body, active_personal_skill_versions=versions)
        return client.post(path + "/messages", json=payload)

    frames = events(send(dict.fromkeys(ids, 1)))
    for legacy in (False, True):
        if legacy:
            versions = dict.fromkeys(sorted(ids, reverse=True), 1)
            sent = SendMessage(**body, active_personal_skill_versions=versions)
            with Session(client.app.state.engine) as db, db.begin():
                run = db.get(ChatRun, frames[0]["run_id"])
                run.fingerprint = sha256(sent.model_dump_json().encode()).hexdigest()
        for order in permutations(ids):
            versions = dict.fromkeys(order, 1)
            assert events(send(versions)) == frames
            versions[order[0]] += 1
            assert send(versions).json()["code"] == "CHAT_IDEMPOTENCY_CONFLICT"
    assert len(pi.requests) == 1 and not data(client.get(path + "/attachments"))["items"]
