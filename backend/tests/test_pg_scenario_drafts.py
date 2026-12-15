"""Serialize concurrent S15 saves in the disposable PostgreSQL fixture."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import test_postgres_projects as sandbox
from sqlalchemy import text
from test_project_pg import BASE, PAYLOAD
from test_scenario_catalog import KB
from test_scenario_drafts import payload, zone

pytestmark = sandbox.pytestmark
pg = sandbox.pg


def test_first_save_revision_races_and_revocation(pg):
    client, admin, _, member, uid = pg
    pid = "pg_scenes"
    with admin.begin() as db:
        db.execute(text("UPDATE iam_users SET role_id='maintainer' WHERE user_id=:u"), {"u": uid})
    project = PAYLOAD | dict(id=pid, initial_members=[dict(user_id=uid, role_id="maintainer")])
    assert client.post(BASE, json=project).status_code == 201
    url = KB.replace("proj_kb", pid)
    body = payload(client, url)

    def race():
        ready = Barrier(2, timeout=10)

        def submit(headers):
            ready.wait()
            return client.post(zone(url) + "/drafts", headers=headers, json=body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, [{}, member]))
        assert sorted(r.status_code for r in responses) == [201, 409], [r.text for r in responses]
        return next(r.json()["data"] for r in responses if r.is_success)

    first = race()
    body.update(proposal_id=first["proposal_id"], expected_revision=1)
    assert race()["revision"] == 2
    with admin.begin() as db:
        db.execute(
            text("DELETE FROM project_members WHERE project_id=:p AND user_id=:u"),
            {"p": pid, "u": uid},
        )
    body.update(expected_revision=2)
    assert client.post(zone(url) + "/drafts", headers=member, json=body).status_code == 403


def test_latest_yaml_after_another_writer_advances_the_baseline(pg, tmp_path):
    from sqlalchemy import event
    from test_scenario_catalog import BASE as original
    from test_scenario_catalog import PATH

    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    client, admin, *_ = pg
    pid = "pg_head"
    assert client.post(BASE, json=PAYLOAD | dict(id=pid)).status_code == 201
    engine = client.app.state.engine

    def advance(raw):
        return commit_zone_c_file_baseline(
            admin,
            pid,
            file_path=PATH,
            yaml_content=raw,
            actor_user_id="maintainer",
            zone_c_git_root=tmp_path,
        ).commit_sha

    head = advance(original)
    updates = []

    def race(conn, cursor, statement, params, context, many):
        if "FOR UPDATE" in statement and not updates:
            updates.append(advance(original.replace("机票业务", "新的基准说明")))

    event.listen(engine, "before_cursor_execute", race)
    try:
        response = client.post(
            zone(KB.replace("proj_kb", pid)) + "/drafts",
            json=dict(
                file_path=PATH,
                operation="update",
                scenario_ref="scenario:air__adp",
                base_commit=head,
                a_snapshot_ref="a_snap_empty",
                expected_revision=0,
                yaml_content=original,
            ),
        )
    finally:
        event.remove(engine, "before_cursor_execute", race)
    assert updates and response.status_code == 409, response.text
    assert "新的基准说明" in response.json()["data"]["current"]["yaml_content"]


def test_scenario_review_cannot_replay_after_project_removal(pg, tmp_path, monkeypatch):
    from test_scenario_catalog import read
    from test_scenario_review import decision, post

    client, admin, _, member, uid = pg
    monkeypatch.setitem(
        client.app.state._state,
        "settings",
        client.app.state.settings.model_copy(update={"zone_c_git_root": tmp_path / "repos"}),
    )
    pid = "pg_review_long_project_id"
    with admin.begin() as db:
        db.execute(text("UPDATE iam_users SET role_id='maintainer' WHERE user_id=:u"), {"u": uid})
    project = PAYLOAD | dict(id=pid, initial_members=[dict(user_id=uid, role_id="maintainer")])
    assert client.post(BASE, json=project).status_code == 201
    url = KB.replace("proj_kb", pid)
    draft = post(client, zone(url) + "/drafts", **payload(client, url))
    proposal = draft["proposal_id"]
    item = f"/api/v1/distillation/{pid}/items/{proposal}"
    review = decision(read(client, item))
    from contextlib import contextmanager

    from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter

    original = ZoneCGitAdapter.project_lock

    @contextmanager
    def revoke_on_lock(repo):
        with original(repo):
            with admin.begin() as db:
                db.execute(
                    text("DELETE FROM project_members WHERE project_id=:p AND user_id=:u"),
                    {"p": pid, "u": uid},
                )
            yield

    post(client, item + "/decide", **review)
    target = dict(proposal_id=proposal, revision=1)
    with monkeypatch.context() as patch:
        patch.setattr(ZoneCGitAdapter, "project_lock", revoke_on_lock)
        assert client.post(zone(url) + "/commits", headers=member, json=target).status_code == 403
    assert client.post(item + "/decide", headers=member, json=review).status_code == 403
    result = post(client, zone(url) + "/commits", **target)
    assert read(client, url)["commit_sha"] == result["commit_sha"]
    assert client.post(zone(url) + "/commits", headers=member, json=target).status_code == 403


def test_opposite_decisions_are_serialized(pg):
    import time

    from test_scenario_catalog import read
    from test_scenario_review import decision, post

    client, admin, *_ = pg
    pid = "pg_decision_race"
    assert client.post(BASE, json=PAYLOAD | dict(id=pid)).is_success
    url = KB.replace("proj_kb", pid)
    draft = post(client, zone(url) + "/drafts", **payload(client, url))
    item = f"/api/v1/distillation/{pid}/items/{draft['proposal_id']}"
    approve = decision(read(client, item))
    reject = dict(action="reject", expected_revision=1, comment="请补证")
    with ThreadPoolExecutor(max_workers=2) as pool:
        with admin.begin() as db:
            db.execute(text("SELECT 1 FROM projects WHERE project_id=:p FOR UPDATE"), {"p": pid})
            db.execute(
                text("SELECT 1 FROM distillation_proposals WHERE project_id=:p FOR UPDATE"),
                {"p": pid},
            )
            calls = [
                pool.submit(client.post, item + "/decide", json=data) for data in (approve, reject)
            ]
            for _ in range(200):
                db.execute(text("SELECT pg_stat_clear_snapshot()"))
                if (
                    db.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE cardinality(pg_blocking_pids(pid)) > 0"
                        )
                    )
                    >= 2
                ):
                    break
                time.sleep(0.025)
            else:
                raise AssertionError("Both decisions must reach the database lock")
        assert sorted(c.result().status_code for c in calls) == [200, 409]
    assert len(read(client, item)["decisions"]) == 1
