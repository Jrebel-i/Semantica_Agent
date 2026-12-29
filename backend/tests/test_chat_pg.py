"""A chat answer pins its own release, including while archived."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
import test_pg_store as store
from native_air import reviewed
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

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


@pytest.mark.parametrize("scan", [False, True], ids=["retire-after-deletion", "concurrent-scan"])
def test_archived_answer_pins_release_until_deletion(
    stores, sandbox_pg, monkeypatch, tmp_path, scan
):
    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    state = client.app.state
    monkeypatch.setattr(state.settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(state.settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(state.settings, "credential_active_key_version", "v1")
    from test_agent_runners_and_probes import runner_catalog

    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    source = "ontology/air.ontology.yaml"
    reviewed(client, pid, {source: _air_docs()[source]})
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
                body = dict(
                    BODY, content="安卓端口径是什么？", attachments=[draft["attachment_id"]]
                )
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
            _check_ticket_scope(client, reader, pid, old, path, frames[0]["message_id"])
            _concurrent_selection(client, path, monkeypatch)
            if scan:
                _concurrent_scan(client, path)
                return
            preview = data(
                client.post(
                    path + "/share-preview",
                    json={"message_id": frames[0]["message_id"]},
                )
            )
            snapshots = {}
            for days in (30, 7, 1):
                snapshot = dict(
                    message_id=frames[0]["message_id"],
                    preview_digest=preview["preview_digest"],
                    expires_days=days,
                )
                item = data(client.patch(path, json={"share": snapshot}))["shares"][0]
                assert all(item[k] == preview[k] for k in preview if k != "preview_digest")
                expires = datetime.fromisoformat(item["expires_at"])
                assert expires - datetime.fromisoformat(item["created_at"]) == timedelta(days=days)
                url = "/api/v1/chat/shares/" + item["share_id"]
                snapshots[url] = item
            assert len(snapshots) == 3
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
    for url, item in snapshots.items():
        assert data(client.get(url)) == item and item["release_id"] == old
        assert "memo.md" not in str(item)
    data(client.delete(path))
    assert all(client.get(url).status_code == 404 for url in snapshots)
    assert retire_release(builder, owner, pid, old, retain_for=age)


def _check_ticket_scope(client, reader, pid, release_id, path, message_id):
    import pytest
    from sqlalchemy import select, update
    from sqlalchemy.exc import DBAPIError
    from test_project_mcp import account, call, initialize

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.evaluation.models import Recall, bind_recall

    url = "/mcp/" + pid
    h = initialize(client, account(client, project=pid)[0], url)

    def examples():
        return call(client, h, url=url, query="安卓端", zones=["TICKETS"])["structuredContent"][
            "similar_tickets"
        ]

    def vote():
        return data(client.post(path + "/messages/" + message_id + "/upvote-ticket"))["ticket_id"]

    with ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(vote) for _ in range(2)]
        first, second = [task.result() for task in pending]
    assert first == second and not examples()
    endpoint = "/api/v1/tickets/" + pid + "/" + first
    assert data(client.post(endpoint + "/approve"))["status"] == "approved"
    assert [t["ticket_id"] for t in examples()] == [first]
    with Session(reader) as db:
        assert not db.scalar(select(Recall))
        for other in (
            ("other", release_id, "postgresql"),
            (pid, "old", "postgresql"),
            (pid, release_id, "legacy"),
        ):
            bind_recall(db, *other)
            assert not db.scalar(select(Recall))
            # Release scopes are transaction-local, including a negative lookup.
            db.rollback()
        bind_recall(db, pid, release_id, "postgresql")
        assert db.scalar(select(Recall)).ticket_id == first
        with pytest.raises(AppError) as denied:
            bind_recall(db, "other", release_id, "postgresql")
        assert denied.value.code == "PROJECT_PG_CHECK_FAILED"
        assert db.scalar(select(Recall)).ticket_id == first
        with pytest.raises(DBAPIError):
            db.execute(update(Recall).values(project_id="other"))
    cases = "/api/v1/eval/" + pid + "/cases"
    with ThreadPoolExecutor(2) as pool:
        both = [pool.submit(client.post, endpoint + "/promote-to-eval") for _ in range(2)]
        ids = [data(t.result())["case_id"] for t in both]
        (item,) = data(client.get(cases))["items"]
        assert ids == [item["case_id"]] * 2
        both = [
            pool.submit(
                client.put, cases + "/" + ids[0], json=dict(action="approve", expected_revision=1)
            )
            for _ in range(2)
        ]
        assert sorted(t.result().status_code for t in both) == [200, 409]
    data(client.delete(endpoint))
    assert data(client.get(cases))["items"][0]["revision"] == 2
    assert not examples()
    assert client.delete(url, headers=h).is_success


def test_ticket_policy_drift_fails_closed(stores, sandbox_pg):
    import pytest
    from sqlalchemy import text

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.evaluation.models import bind_recall

    pid, _, reader, _ = stores
    admin = sandbox_pg[1]
    with admin.begin() as db:
        old = db.scalar(text("SELECT with_check FROM pg_policies WHERE tablename='ticket_recall'"))
        db.execute(text("ALTER POLICY ticket_scope ON public.ticket_recall WITH CHECK (true)"))
    try:
        with Session(reader) as db, pytest.raises(AppError, match="工单隔离"):
            bind_recall(db, pid, "version", "postgresql")
    finally:
        with admin.begin() as db:
            db.exec_driver_sql(
                f"ALTER POLICY ticket_scope ON public.ticket_recall WITH CHECK ({old})"
            )


def _concurrent_selection(client, path, monkeypatch):
    from semantica_agent.modules.chat import choices

    state = client.app.state
    calls = []

    def decide(state, ctx, result, kind, question, *, dialect=None):
        ref = result["c_zone_hits"][0]["entity_ref"]
        return choices.Decision(
            question="终端口径",
            options=[
                dict(
                    key=key,
                    title=key,
                    description="口径说明",
                    evidence_ref=ref,
                    selected_refs=[ref],
                    can_generate_sql=False,
                )
                for key in ("终端", "渠道")
            ],
        )

    def stream(req):
        calls.append(req)
        yield {"type": "ready"}
        answer = yield {"type": "search"}
        assert answer["selected_meaning"]["title"] == "终端"
        yield {"type": "text", "text": "终端定义"}
        yield {"type": "completed"}

    with monkeypatch.context() as patch:
        patch.setattr(choices, "assess", decide)
        patch.setattr(state.chat_sandbox, "stream", stream)
        draft = data(client.post(path + "/attachments", files={"file": ("note.md", b"original")}))
        body = dict(
            BODY, content="安卓端", attachments=[draft["attachment_id"]], client_request_id="pause"
        )
        frames = events(client.post(path + "/messages", json=body))
        url = path + "/clarifications/" + frames[-1]["clarification_id"]
        from semantica_agent.modules.chat.models import ChatRun

        with Session(state.engine) as db:
            saved = db.get(ChatRun, frames[-1]["run_id"]).clarification
            assert calls[0].attachments[0]["content_b64"] not in str(saved)
        for suffix, body in [
            ("/resolve", dict(selected_option_key="终端", expected_revision=0)),
            ("/continue", dict(expected_revision=1)),
        ]:
            with ThreadPoolExecutor(2) as workers:
                both = [workers.submit(client.post, url + suffix, json=body) for _ in range(2)]
                first, second = [events(f.result()) for f in both]
                assert first == second
        assert first[-2]["delta"] == "终端定义"
        with Session(state.engine) as db:
            assert "files" not in db.get(ChatRun, frames[-1]["run_id"]).clarification
        assert len(calls) == 2 and calls[0].attachments == calls[1].attachments
        assert len([f for f in first if f.get("selected_option_key")]) == 1


def _concurrent_scan(client, path):
    from test_distillation_scans import window

    pid = data(client.get(path))["project_id"]
    scan_url = "/api/v1/distillation/" + pid + "/conversation/extract"
    with ThreadPoolExecutor(2) as workers:
        both = [workers.submit(client.post, scan_url, json=window()) for _ in range(2)]
        reports = [data(f.result()) for f in both]
    assert sorted(r["queued"] for r in reports) == [0, 1], reports
    assert sum(r["deduplicated"] for r in reports) == 1
