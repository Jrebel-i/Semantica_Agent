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
