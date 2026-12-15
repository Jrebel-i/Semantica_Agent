import csv
from io import StringIO

from sqlalchemy import select
from test_agent_runners_and_probes import _seed_user
from test_chat_sessions import data
from test_query_execution import card as card
from test_query_execution import warehouse as warehouse
from test_query_results import complete, url
from test_query_worker import confirmed as confirmed

from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.query.execution import Execution, QueryPlan

API = "/api/v1/admin/audit-logs"
MEMBERS = "/api/v1/projects/proj_dw/members"


def test_filtered_ledger_and_download_are_linked(confirmed):
    client, _, factory, _ = confirmed
    status, key = complete(confirmed, [dict(name="private-row", amount=7)])
    assert status == "succeeded"
    with factory() as db:
        row = db.get(Execution, key)
        release = db.get(QueryPlan, row.slot).release_id
    res = client.get(url(key) + "?format=csv", headers={"X-Request-Id": "export-test"})
    assert res.status_code == 200
    where = dict(project_id="proj_dw", target_id=key, category="query")
    pages = []
    for page in range(1, 10):
        result = data(client.get(API, params=dict(where, page_size=2, page=page)))
        assert result["page"] == page and result["page_size"] == 2
        assert result["traces_dropped"] >= 0
        pages.extend(result["items"])
        if len(pages) >= result["total"]:
            break
    assert len(pages) == len({e["audit_id"] for e in pages}) == result["total"]
    assert {
        "query_confirm",
        "query_submit",
        "query_complete",
        "query_export",
        "query_export_csv",
    } <= {e["action"] for e in pages}
    assert all(
        e["release_id"] == release and e["target_id"] == key and e["created_at"].endswith("Z")
        for e in pages
    )
    assert (
        len(
            {
                e["request_id"]
                for e in pages
                if e["action"] in ("query_confirm", "query_submit", "query_complete")
            }
        )
        == 1
    )
    exports = data(client.get(API, params=dict(request_id="export-test")))
    assert exports["total"] == 2
    trace_id = exports["items"][0]["request_id"]
    assert (
        trace_id.startswith("req_h_")
        and data(client.get(API, params={"request_id": trace_id}))["items"] == exports["items"]
    )
    res = client.get(API + "/export", params=where, headers={"X-Request-Id": "audit-download"})
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    assert "export-test" not in res.text
    assert list(csv.DictReader(StringIO(res.content.decode("utf-8-sig")))) == pages
    assert all(
        word not in res.text
        for word in ["private-row", "SELECT", "reason_code", "session_id", "actor_username"]
    )
    (event,) = data(client.get(API, params={"request_id": "audit-download"}))["items"]
    assert event["action"] == "audit_export" and event["category"] == "iam"
    with factory() as db:
        assert db.scalar(select(AuthAuditLog).where(AuthAuditLog.audit_id == event["audit_id"]))


def test_membership_and_platform_only(card):
    client, _, _, _ = card
    member = _seed_user(
        client.app.state.settings, user_id="maint_test", username="maint_test", role_id="maintainer"
    )
    v = data(client.get(MEMBERS))["members_version"]
    data(
        client.put(
            MEMBERS,
            headers={"X-Request-Id": "grant-test"},
            json=dict(
                expected_version=v, members=[dict(user_id="maint_test", role_id="maintainer")]
            ),
        )
    )
    for path in [API, API + "/export"]:
        assert client.get(path, headers=member).status_code == 403
    events = data(
        client.get(API, params=dict(category="iam", project_id="proj_dw", request_id="grant-test"))
    )["items"]
    assert {(e["action"], e["target_id"]) for e in events} == {
        ("project_members_updated", "proj_dw"),
        ("project_member_granted", "maint_test"),
    }
    data(client.put(MEMBERS, json=dict(expected_version=v + 1, members=[])))
    (revocation,) = data(
        client.get(API, params=dict(target_id="maint_test", action="project_member_revoked"))
    )["items"]
    assert revocation["project_id"] == "proj_dw"
    for bad in [dict(page=0), dict(page_size=101), dict(category="x"), dict(action="x" * 65)]:
        assert client.get(API, params=bad).status_code == 422


def test_storage_failure_rolls_back_grants_and_prevents_both_downloads(confirmed, monkeypatch):
    from fastapi.testclient import TestClient

    from semantica_agent.modules.query import result_store

    client, _, factory, _ = confirmed
    status, key = complete(confirmed, [dict(name="sensitive-row", amount=7)])
    assert status == "succeeded"
    before = data(client.get(MEMBERS))
    with factory.begin() as db:
        db.connection().exec_driver_sql("""
            CREATE TRIGGER deny_audit BEFORE INSERT ON auth_audit_logs
            BEGIN SELECT RAISE(ABORT,'audit offline'); END""")
    monkeypatch.setattr(
        result_store, "verified_file", lambda *a: (_ for _ in ()).throw(AssertionError())
    )
    http = TestClient(client.app, headers=dict(client.headers), raise_server_exceptions=False)
    r = http.put(MEMBERS, json=dict(expected_version=before["members_version"], members=[]))
    assert r.status_code >= 500
    assert data(client.get(MEMBERS)) == before
    assert client.get(url(key) + "?format=csv").status_code == 503
    r = http.get(API + "/export")
    assert r.status_code >= 500 and "content-disposition" not in r.headers
    assert "audit offline" not in r.text


def test_export_limit_and_csv_injection(warehouse, monkeypatch):
    from semantica_agent.modules.operations import audit

    client, _, factory, _ = warehouse
    with factory.begin() as db:
        audit._record_audit(
            db,
            action="login",
            request_id="-1+7",
            actor_user_id="@test",
            outcome="success",
            now=audit._utc_now(),
        )
    res = client.get(API + "/export", params={"request_id": "-1+7"})
    (row,) = list(csv.DictReader(StringIO(res.content.decode("utf-8-sig"))))
    assert row["actor_user_id"] == "'@test" and row["request_id"] == "'-1+7"
    monkeypatch.setattr(audit, "EXPORT_LIMIT", 1)
    r = client.get(API + "/export")
    assert r.status_code == 422 and r.json()["code"] == "AUDIT_EXPORT_LIMIT"


def test_audit_migration_recovers_only_known_identifiers(tmp_path):
    import sqlite3

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config, run_migrations

    path = tmp_path / "legacy.db"
    dburl = f"sqlite:///{path}"
    command.upgrade(build_alembic_config(dburl), "0051_query_analysis")
    with sqlite3.connect(path) as db:
        for i, (action, reason) in enumerate(
            [
                ("user_grant_updated", "user:r:active"),
                ("query_submit", "proj"),
                ("login", "secret"),
                ("project_members_updated", "p:v2"),
            ]
        ):
            db.execute(
                """INSERT INTO auth_audit_logs
                (audit_id,action,reason_code,request_id,session_id,created_at,outcome)
                VALUES(?,?,?,'r','s',CURRENT_TIMESTAMP,'success')""",
                (str(i), action, reason),
            )
    run_migrations(dburl)
    run_migrations(dburl)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM auth_audit_logs WHERE legacy_key LIKE 'req_h_%'"
        ).fetchone() == (4,)
        assert db.execute(
            "SELECT category,project_id,target_id FROM auth_audit_logs ORDER BY audit_id"
        ).fetchall() == [
            ("iam", None, "user"),
            ("query", "proj", "s"),
            ("iam", None, None),
            ("iam", "p", "p"),
        ]


def test_keyword_and_cutoff_survive_intervening_writes(warehouse):
    from semantica_agent.modules.iam.usecases import _record_audit, _utc_now

    client, _, factory, _ = warehouse

    def append(action, request):
        with factory.begin() as db:
            _record_audit(db, action=action, outcome="success", request_id=request, now=_utc_now())

    for name in ("role_created", "role_updated", "build_published"):
        append(name, "unique_needle")
    where = dict(keyword="NEEDLE", page_size=1)
    first = data(client.get(API, params=where))
    assert first["total_pages"] == first["total"] == 2
    append("role_updated", "unique_needle")
    second = data(client.get(API, params=dict(where, page=2, cutoff=first["cutoff"])))
    assert second["total"] == 2
    csvfile = client.get(API + "/export", params=dict(keyword="NEEDLE", cutoff=first["cutoff"]))
    rows = list(csv.DictReader(StringIO(csvfile.content.decode("utf-8-sig"))))
    assert rows == [
        {k: v or "" for k, v in row.items()} for row in first["items"] + second["items"]
    ]
    assert data(client.get(API, params=where))["total"] == 3
    assert client.get(API, params={"cutoff": "broken"}).status_code == 422


def test_initial_member_is_audited_before_project_commit(warehouse):
    client, _, factory, _ = warehouse
    _seed_user(
        client.app.state.settings, user_id="initial_user", username="initial", role_id="user"
    )
    payload = dict(
        id="proj_initial",
        name="Initial",
        type="knowledge_only",
        initial_members=[dict(user_id="initial_user", role_id="user")],
    )
    data(client.post("/api/v1/projects", json=payload))
    (event,) = data(
        client.get(API, params=dict(project_id=payload["id"], target_id="initial_user"))
    )["items"]
    assert event["action"] == "project_member_granted"
    with factory.begin() as db:
        db.connection().exec_driver_sql("""CREATE TRIGGER reject_grant BEFORE INSERT
            ON auth_audit_logs WHEN NEW.action='project_member_granted'
            BEGIN SELECT RAISE(ABORT,'audit offline'); END""")
    assert (
        client.post(
            "/api/v1/projects", json=dict(payload, id="proj_denied", name="Denied")
        ).status_code
        == 503
    )
    from semantica_agent.modules.projects.models import Project

    with factory() as db:
        assert db.get(Project, "proj_denied") is None
