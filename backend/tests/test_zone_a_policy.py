import json

import pytest
from sqlalchemy import select
from test_build_incremental import URL, execute, submit
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Build

API = "/api/v1/builds/proj_kb/zone-a-policy"
DOC = "/api/v1/knowledge/proj_kb/zone-a/documents"


def preview(client):
    result = client.get(API)
    assert result.status_code == 200, result.text
    return result.json()["data"]


def change(state, mode="frozen", **options):
    data = dict(
        expected_release=state["release_id"],
        preview_sha256=state["preview_sha256"],
        mode=mode,
        online_recall=mode == "bootstrap",
        reason="完成依据复核",
        reviews={doc["version_id"]: "background" for doc in state["documents"]},
        regression="gold-01 逐题核对引用无差异",
    )
    return {**data, **options}


def upload(client):
    return client.post(DOC, files=[("files", ("more.md", b"# Other\nmore", "text/markdown"))])


def test_transition_fences_writes_and_does_not_reenable_via_rollback(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    state = preview(client)
    assert state["mode"] == "bootstrap" and state["online_recall"]
    assert len(state["documents"]) == 1
    assert client.post(API, json=change(state, reviews={})).status_code == 409
    assert client.post(API, json=change(state, online_recall=True)).status_code == 422
    result = client.post(API, json=change(state))
    assert result.status_code == 200, result.text
    assert preview(client)["mode"] == "bootstrap"
    assert upload(client).status_code == 409
    execute(client, result.json()["data"]["job_id"])
    frozen = preview(client)
    assert frozen["mode"] == "frozen" and not frozen["online_recall"]
    assert client.post(API, json=change(state)).status_code == 409
    assert upload(client).status_code == 409
    with create_session_factory(client.app.state.engine)() as db:
        manifest = json.loads(
            db.scalar(select(Build.manifest).where(Build.release_id == frozen["release_id"]))
        )
    assert manifest["documents"] and all(c["zone"] != "A" for c in manifest["chunks"])
    rollback = URL.removesuffix("/jobs") + f"/snapshots/{state['release_id']}/rollback"
    assert client.get(rollback).json()["data"]["current"]["document_mode"] == "frozen"
    assert (
        client.post(rollback, json=dict(expected_release_id=frozen["release_id"])).status_code
        == 409
    )
    assert client.post(API, json=change(frozen, "bootstrap")).status_code == 409
    result = client.post(API, json=change(frozen, "bootstrap", authorize_unfreeze=True))
    assert result.status_code == 200, result.text
    execute(client, result.json()["data"]["job_id"])
    assert upload(client).status_code == 200


@pytest.mark.parametrize("mode", ["frozen", "continuous"])
def test_recall_off_skips_document_chunking_but_keeps_verified_evidence(kb, monkeypatch, mode):
    from semantica_agent.modules.builds import sources

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))

    def manifest():
        release = preview(client)["release_id"]
        with create_session_factory(client.app.state.engine)() as db:
            return json.loads(db.scalar(select(Build.manifest).where(Build.release_id == release)))

    initial = manifest()
    assert initial["chunks"] and initial["documents"] and initial["mentions"]
    grouped = []
    line_groups = sources._line_groups

    def track(lines):
        grouped.append(len(lines))
        return line_groups(lines)

    with monkeypatch.context() as patch:
        patch.setattr(sources, "_line_groups", track)
        job = client.post(API, json=change(preview(client), mode)).json()["data"]["job_id"]
        execute(client, job)
        assert submit(client) == job
        archived = manifest()
        assert not grouped
        assert not archived["chunks"]
        for key in ("graph", "documents", "a_version", "mentions"):
            assert archived[key] == initial[key]

    resume = change(preview(client), "bootstrap", authorize_unfreeze=True)
    execute(client, client.post(API, json=resume).json()["data"]["job_id"])
    assert manifest()["chunks"] == initial["chunks"]


def test_failed_candidate_releases_write_fence_and_keeps_previous_mode(kb, monkeypatch):
    from semantica_agent.modules.builds import worker
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    state = preview(client)
    for options in [
        dict(regression_differences=1),
        dict(regression=""),
        dict(reviews={state["documents"][0]["version_id"]: "covered"}),
    ]:
        assert client.post(API, json=change(state, **options)).status_code == 409
    job = client.post(API, json=change(state)).json()["data"]["job_id"]
    assert preview(client)["pending_mode"] == "frozen"

    def broken(*args):
        raise ValueError("fixture")

    monkeypatch.setattr(worker, "_publish", broken)
    assert run_claimed_job(client.app.state.engine, job, settings=settings) == "failed"
    assert preview(client)["mode"] == "bootstrap"
    assert upload(client).status_code == 200
    assert client.post(API, json=change(state)).status_code == 409


def test_continuous_keeps_writes_and_future_builds_exclude_a(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    job = client.post(API, json=change(preview(client), "continuous")).json()["data"]["job_id"]
    execute(client, job)
    publish_version(client, settings, "新版")
    execute(client, submit(client, "full"))
    current = client.get(URL).json()["data"]["current"]
    assert current["document_mode"] == "continuous" and not current["online_recall"]
    assert client.get(API, headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_upload_parsed_before_freeze_cannot_write_and_reader_cannot_switch(kb, monkeypatch):
    from test_zone_c_git_commit import _seed_user_headers

    from semantica_agent.modules.documents import usecases

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    payload = change(preview(client))
    user = _seed_user_headers(settings, user_id="usr_reader", username="reader", role_id="user")
    assert client.put(
        "/api/v1/projects/proj_kb/members",
        json=dict(expected_version=1, members=[dict(user_id="usr_reader", role_id="user")]),
    ).is_success
    assert client.get(API, headers=user).status_code == 403
    assert client.post(API, json=payload, headers=user).status_code == 403
    from semantica_agent.modules.builds.document_policy import PolicyChange
    from semantica_agent.modules.builds.schemas import BuildInput
    from semantica_agent.modules.builds.usecases import submit_build
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session

    engine = client.app.state.engine
    actor = resolve_authenticated_session(
        engine, settings, client.headers["Authorization"].split()[1]
    )
    parse = usecases.parse_document_bytes

    def freeze(**kwargs):
        result = parse(**kwargs)
        submit_build(
            engine,
            settings,
            "proj_kb",
            actor,
            BuildInput(mode="full", trigger_reason="freeze"),
            "test",
            change=PolicyChange(**payload),
        )
        return result

    monkeypatch.setattr(usecases, "parse_document_bytes", freeze)
    assert upload(client).status_code == 409
    assert preview(client)["pending_tasks"] == 0


def test_frozen_manifest_cannot_be_overridden_by_projection(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    execute(client, client.post(API, json=change(preview(client))).json()["data"]["job_id"])
    release = preview(client)["release_id"]
    for value in (None, "continuous"):
        with create_session_factory(client.app.state.engine).begin() as session:
            session.scalar(select(Build).where(Build.release_id == release)).document_mode = value
        assert upload(client).status_code == 409


def test_checkpoint_cache_never_replaces_live_write_checks(kb, monkeypatch):
    from itertools import product

    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds import document_policy
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.builds.policy import digest
    from semantica_agent.modules.documents.checkpoints import Checkpoints
    from semantica_agent.modules.documents.models import ZoneAMigrationTask

    client, settings = kb
    factory = create_session_factory(client.app.state.engine)
    publish_version(client, settings)
    job = submit(client, "full")
    execute(client, job)
    tid = upload(client).json()["data"]["items"][0]["task_id"]
    checkpoints = Checkpoints(factory, tid, 1, "")
    with factory() as db:
        original = db.get(Build, job).manifest

    def check(expected=None):
        with factory.begin() as db:
            if expected:
                with pytest.raises(AppError) as exc:
                    checkpoints.lock(db)
                assert exc.value.code == expected
            else:
                assert checkpoints.lock(db).task_id == tid

    loads = json.loads
    decoded = []

    def count_manifest(value, *args, **kwargs):
        if value == original:
            decoded.append(True)
        return loads(value, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", count_manifest)
        check()
        check()
        assert len(decoded) == 1
        with factory.begin() as db:
            assert Checkpoints(factory, tid, 1, "").lock(db).task_id == tid
        assert len(decoded) == 2
        patch.setattr(document_policy, "pending", lambda *_: "frozen")
        check("ZONE_A_POLICY_CONFLICT")

    # A cached digest must not hide changed bytes or a pointer from another project.
    other = dict(id="other", name="Other", type="knowledge_only", initial_members=[])
    assert client.post("/api/v1/projects", json=other).status_code == 201
    with factory.begin() as db:
        db.add(CurrentRelease(project_id="other", release_id=db.get(Build, job).release_id))
        db.get(ZoneAMigrationTask, tid).project_id = "other"
    check("BUILD_BASE_INVALID")
    with factory.begin() as db:
        db.get(ZoneAMigrationTask, tid).project_id = "proj_kb"
        db.get(Build, job).manifest += " "
    check("BUILD_BASE_INVALID")

    default = dict(mode="bootstrap", online_recall=True)
    policies = [
        default,
        dict(default, reviews={"v": "covered"}),
        dict(mode="continuous", online_recall=False),
        dict(mode="frozen", online_recall=False),
    ]
    for policy, projection in product(policies, [None, "bootstrap", "continuous", "frozen"]):
        with factory.begin() as db:
            row = db.get(Build, job)
            row.manifest = json.dumps(dict(loads(original), a_policy=policy))
            row.published_digest = digest(row.manifest)
            row.document_mode = projection
        matches = projection == policy["mode"] or (projection is None and policy == default)
        allowed = matches and policy["mode"] != "frozen"
        check(None if allowed else "ZONE_A_POLICY_CONFLICT")


def test_only_reviewed_live_rules_count_for_coverage():
    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.document_policy import check_coverage

    node = dict(id="metric:m", zone="C", file_path="metrics.yaml", sources=["doc"])
    view = dict(
        graph=[node],
        evidence={},
        reviews={"metrics.yaml": dict(anchors=[["doc", "v"]])},
        quarantine={"table:other": ["lineage_only"], "metric:old": ["已废弃"]},
        documents={"doc": {"version_id": "v"}},
    )
    check_coverage(view, view)
    candidate = dict(
        view, graph=[], evidence={"metric:m": node}, quarantine={"metric:m": ["expired"]}
    )
    with pytest.raises(AppError):
        check_coverage(view, candidate)
    with pytest.raises(AppError):
        check_coverage(view, dict(view, graph=[]))


def test_only_confirmed_replacement_retires_finished_candidates(kb):
    from test_document_snapshots import ZONE, confirm, deliver, stage

    from semantica_agent.modules.documents.models import ZoneAMigrationTask

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = stage(client, "过渡版本")
    digest = deliver(client, settings, old)
    path = f"{ZONE}/migration-tasks/{old['task_id']}"
    assert preview(client)["pending_tasks"] == 1
    latest = stage(client, "最新版本")
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as db:
        db.get(ZoneAMigrationTask, old["task_id"]).legacy_baseline = True
    assert preview(client)["pending_tasks"] == 2
    confirm(client, settings, latest)
    assert client.post(path + "/confirm", json={"manifest_sha256": digest}).status_code == 409
    assert client.post(path + "/run").json()["data"]["stage"] == "staged_candidate"
    execute(client, submit(client, "full"))
    state = preview(client)
    assert state["pending_tasks"] == 0 and not state["blockers"]
    for stage_name, count in [("generated", 1), ("stale_ignored", 0)]:
        with factory.begin() as db:
            task = db.get(ZoneAMigrationTask, old["task_id"])
            task.stage = stage_name
            task.stale_ignored = stage_name == "stale_ignored"
        assert preview(client)["pending_tasks"] == count
    result = client.post(API, json=change(state))
    assert result.status_code == 200, result.text
    execute(client, result.json()["data"]["job_id"])
    assert preview(client)["mode"] == "frozen"
    assert client.post(path + "/confirm", json={"manifest_sha256": digest}).status_code == 409


def test_frozen_blocks_online_anchors_and_ticket_search_in_pinned_and_new_sessions(kb, monkeypatch):
    from test_project_mcp import account, call, initialize

    from semantica_agent.modules.mcp import evidence

    client, settings = kb
    doc = publish_version(client, settings)
    execute(client, submit(client, "full"))
    token, _ = account(client)
    pinned = initialize(client, token)
    example = dict(ticket_id="example", question="初版")
    monkeypatch.setattr(evidence, "similar_tickets", lambda *_: [example])

    def search(headers, **options):
        return call(client, headers, query="初版", **options)["structuredContent"]

    before = search(pinned)
    assert before["similar_tickets"] == [example]
    row = before["a_zone_chunks"][0]
    read = dict(zone="A", path=row["file_path"], anchor=row["anchor"])
    assert "初版" in str(call(client, pinned, "read_knowledge_doc", **read))
    job = client.post(API, json=change(preview(client))).json()["data"]["job_id"]
    execute(client, job)
    assert call(client, pinned, "read_knowledge_doc", **read)["isError"]
    for headers in (pinned, initialize(client, token)):
        for options in ({}, {"zones": ["TICKETS"]}, {"zones": ["A", "TICKETS"]}):
            result = search(headers, **options)
            assert not result["similar_tickets"]
            assert not result["a_zone_chunks"]
    history = client.get(DOC + "/" + doc["doc_id"], params={"version_id": doc["version_id"]})
    assert history.is_success and "初版" in history.text


def test_web_chat_does_not_supplement_frozen_knowledge_from_tickets(chat, monkeypatch):
    from test_chat_runs import BODY, events, setup
    from test_chat_sessions import data

    from semantica_agent.modules.mcp import evidence

    client, _, path = setup(chat)
    api = API.replace("proj_kb", "kb_gamma")
    first = events(client.post(path + "/messages", json=BODY))
    assert any(frame.get("citations") for frame in first)
    job = data(client.post(api, json=change(data(client.get(api)))))
    execute(client, job["job_id"])
    replay = path + "/runs/" + first[0]["run_id"] + "/events"
    for after in (0, 3):
        history = events(client.get(replay, params={"after": after}))
        assert not any(frame.get("citations") or frame.get("delta") for frame in history)
    calls = []
    monkeypatch.setattr(evidence, "similar_tickets", lambda *_: calls.append(True))
    second = events(client.post(path + "/messages", json=dict(BODY, client_request_id="after")))
    assert any("A 区已冻结" in frame.get("summary", "") for frame in second)
    assert not calls and not any(frame.get("citations") for frame in second)
