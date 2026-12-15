"""A chat answer pins its own release, including while archived."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import test_pg_store as store
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import DIGEST_PI_V1, TEST_KEK, FakeRunnerVerifier
from test_build_sources import compile_project
from test_chat_runs import API, BODY, KB, Pi, data, events
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_zone_c_git_commit import _air_docs

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_retention import retire_release
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


def test_archived_answer_pins_release_until_deletion(stores, sandbox_pg, monkeypatch, tmp_path):
    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    state = client.app.state
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(state.settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(state.settings, "credential_active_key_version", "v1")
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    source = "ontology/air.yaml"
    commit_zone_c_file_baseline(
        reader,
        pid,
        file_path=source,
        yaml_content=_air_docs()[source],
        actor_user_id=owner,
        zone_c_git_root=state.settings.resolved_zone_c_git_root,
    )
    overlay = compile_project(client, pid)
    path = API + "/" + data(client.post(API, json=dict(KB, project_id=pid)))["session_id"]

    def respond(req):
        state.chat_sandbox.requests.append(req.run_id)
        assert req.attachments[0]["filename"] == "memo.md"
        yield {"type": "ready"}
        hit = yield {"type": "search"}
        assert hit["c_zone_hits"]
        yield {"type": "text", "text": "安卓原生客户端"}
        yield {"type": "completed"}

    state.chat_sandbox = Pi()
    state.chat_sandbox.stream = respond
    for i in range(11):
        version = store._build(stores, model=f"v{i}", overlay=overlay)
        write_candidate(builder, *version, lambda texts: [[1, 0] for _ in texts])
        if not i:
            assert not client.post(path + "/messages", json=BODY).is_success
        store._publish(stores, *version)
        with Session(reader) as db, db.begin():
            db.merge(CurrentRelease(project_id=pid, release_id=version[1]))
        if not i:
            old = version[1]

            draft = data(
                client.post(path + "/attachments", files={"file": ("memo.md", b"private")})
            )

            def send(draft=draft):
                body = dict(BODY, content="安卓端", attachments=[draft["attachment_id"]])
                return events(client.post(path + "/messages", json=body))

            with ThreadPoolExecutor(2) as pool:
                pending = [pool.submit(send) for _ in range(2)]
                frames, duplicate = [task.result() for task in pending]
            assert frames == duplicate and len(state.chat_sandbox.requests) == 1
            assert not data(client.get(path + "/attachments"))["items"]
            assert frames[0]["attachments"] == [draft]
            assert frames[0]["backend"] == "postgresql" and frames[0]["release_id"] == old
            assert frames[2]["citations"][0]["ref"].startswith("concept:")
            assert frames[-2]["delta"] == "安卓原生客户端"
            snapshot = dict(
                message_id=frames[0]["message_id"],
                question_summary="客户端口径",
                answer_summary="按终端区分",
                expires_days=1,
            )
            item = data(client.patch(path, json={"share": snapshot}))["shares"][0]
            url = "/api/v1/chat/shares/" + item["share_id"]
            copy = data(
                client.post(
                    url + "/clone", json={key: BODY[key] for key in ("agent_runner", "model_id")}
                )
            )
            assert copy["shared_summary"]["release_id"] == old
            data(client.patch(API + "/" + copy["session_id"], json={"lifecycle": "archived"}))
            data(client.patch(path, json={"lifecycle": "archived"}))
    age = timedelta(microseconds=1)
    assert not retire_release(builder, owner, pid, old, retain_for=age)
    assert data(client.get(path))["runs"][0]["events"][2]["data"] == frames[2]
    assert (
        data(client.get(url)) == item and item["release_id"] == old and "memo.md" not in str(item)
    )
    data(client.delete(path))
    assert client.get(url).status_code == 404
    assert retire_release(builder, owner, pid, old, retain_for=age)
