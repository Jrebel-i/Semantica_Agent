"""System management panels and their HTTP endpoints require platform administration."""

from itertools import product

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.system.usecases import ensure_bootstrap_state


@pytest.mark.parametrize("resource", ["jobs", "events"])
def test_platform_management_requires_live_admin(migrated_settings_factory, resource):
    """#116. Every management request rechecks the live role, regardless of project hints."""
    settings, _ = migrated_settings_factory()
    admin, member, _ = _setup_admin_and_member(settings)
    url = f"/api/v1/system/{resource}"
    job = resource == "jobs"
    payload = (
        {"kind": "system.noop", "dedupe_key": "test"}
        if job
        else {"title": "test", "detail": "private"}
    )
    payload["project_id"] = "proj_b"
    with TestClient(create_app(settings)) as client:
        created = client.post(url, json=payload, headers=admin)
        assert created.status_code == 201
        key = created.json()["data"]["job_id" if job else "id"]
        detail = f"{url}/{key}"

        def denied(headers, status):
            for path in (url, detail):
                for scope in (None, "proj_b", "another_project"):
                    params = {"project_id": scope} if scope else {}
                    response = client.get(path, params=params, headers=headers)
                    assert response.status_code == status
                    assert key not in response.text
            assert client.post(url, headers=headers, json=payload).status_code == status
            if job:
                recovery = client.post(
                    url + "/recover", headers=headers, json={"execute_inline": True}
                )
                assert recovery.status_code == status

        denied({}, 401)
        denied(member, 403)
        for role in ("user", "admin", "maintainer", "admin"):
            with Session(client.app.state.engine) as db, db.begin():
                db.scalar(select(IamUser).where(IamUser.username == "ops-admin")).role_id = role
            if role == "admin":
                assert client.get(detail, headers=admin).status_code == 200
            else:
                denied(admin, 403)
        assert client.post("/api/v1/auth/logout", headers=admin).status_code == 200
        denied(admin, 401)
        for path in ("/healthz", "/readyz", "/api/v1/system/version", "/api/v1/system/readiness"):
            assert client.get(path).status_code == 200


def test_readiness_requires_one_matching_head_and_a_bootstrap_row(migrated_settings_factory):
    """#15. Public probes agree on migration and bootstrap state through outage and recovery."""
    settings, path = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        state = client.app.state
        head = state.expected_migration_head

        def check(database, migrations):
            ready = database == migrations == "ok"
            for url in ("/readyz", "/api/v1/system/readiness"):
                response = client.get(url)
                assert response.status_code == (200 if ready else 503)
                status = response.json()["data"]
                assert status["checks"] == dict(database=database, migrations=migrations)
                assert status["ready"] is ready and status["expected_migration_head"] == head
            assert client.get("/healthz").status_code == 200

        for heads, bootstrap in product(((), ("older",), (head, "older"), (head,)), (False, True)):
            with state.engine.begin() as db:
                db.execute(text("DELETE FROM alembic_version"))
                for revision in heads:
                    db.execute(
                        text("INSERT INTO alembic_version(version_num) VALUES (:revision)"),
                        dict(revision=revision),
                    )
                db.execute(text("DELETE FROM system_state"))
            if bootstrap:
                ensure_bootstrap_state(state.engine, settings)
            check("ok", "out_of_sync" if heads != (head,) else ("ok" if bootstrap else "missing"))
        offline = path.rename(path.with_suffix(".offline"))
        check("unreachable", "unknown")
        assert not path.exists()
        offline.rename(path)
        check("ok", "ok")
