"""Project provisioning must never silently substitute the legacy stores."""

from fastapi.testclient import TestClient
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app

BASE = "/api/v1/projects"
PAYLOAD = dict(id="pg_one", name="隔离验收", type="knowledge_only", storage_backend="postgresql")


def test_pg_request_without_postgres_is_never_provisioned_on_sqlite(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    admin, user, _ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings)) as client:
        assert client.post(BASE, json=PAYLOAD, headers=user).status_code == 403
        assert (
            client.post(
                BASE, json={**PAYLOAD, "storage_backend": "unknown"}, headers=admin
            ).status_code
            == 422
        )
        result = client.post(BASE, json=PAYLOAD, headers=admin)
        assert result.status_code == 503
        assert result.json()["code"] == "PROJECT_PG_UNAVAILABLE"
        assert not client.get(BASE, headers=admin).json()["data"]["items"]
