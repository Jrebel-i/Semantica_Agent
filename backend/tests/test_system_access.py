"""System management panels and their HTTP endpoints require platform administration."""

import pytest
from fastapi.testclient import TestClient
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app


@pytest.mark.parametrize("resource", ["jobs", "events"])
def test_platform_management_requires_live_admin(migrated_settings_factory, resource):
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
        for headers, status in (({}, 401), (member, 403)):
            for path in (url, detail):
                for suffix in ("", "?project_id=proj_b"):
                    response = client.get(path + suffix, headers=headers)
                    assert response.status_code == status
                    assert key not in response.text
            assert client.post(url, headers=headers, json=payload).status_code == status
            if job:
                assert client.post(url + "/recover", headers=headers, json={}).status_code == status
        assert client.get(detail, headers=admin).status_code == 200
        assert client.post("/api/v1/auth/logout", headers=admin).status_code == 200
        assert client.get(detail, headers=admin).status_code == 401
