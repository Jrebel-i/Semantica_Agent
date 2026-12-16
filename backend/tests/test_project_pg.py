"""Project onboarding is PostgreSQL-only outside local development and tests."""

from fastapi.testclient import TestClient
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app

BASE = "/api/v1/projects"
PAYLOAD = dict(id="pg_one", name="隔离验收", type="knowledge_only", storage_backend="postgresql")


def test_postgres_is_required_on_staging(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    admin, user, _ = _setup_admin_and_member(settings)
    settings = settings.model_copy(update={"app_env": "staging"})
    with TestClient(create_app(settings)) as client:
        assert client.post(BASE, json=PAYLOAD, headers=user).status_code == 403
        assert (
            client.post(
                BASE, json={**PAYLOAD, "storage_backend": "unknown"}, headers=admin
            ).status_code
            == 422
        )
        assert (
            client.post(
                BASE, json={**PAYLOAD, "storage_backend": "legacy"}, headers=admin
            ).status_code
            == 422
        )
        result = client.post(
            BASE, json={"id": "pg_one", "name": "隔离验收", "type": "knowledge_only"}, headers=admin
        )
        assert result.status_code == 503
        assert result.json()["code"] == "PROJECT_PG_UNAVAILABLE"
        assert not client.get(BASE, headers=admin).json()["data"]["items"]


def test_upgrade_refuses_to_relabel_old_projects(tmp_path):
    import sqlite3

    import pytest
    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    path = tmp_path / "old.db"
    config = build_alembic_config(f"sqlite:///{path}")
    command.upgrade(config, "0058_synthesis_tasks")
    with sqlite3.connect(path) as db:
        db.execute("""
            INSERT INTO projects (project_id,name,description,project_type,git_repo_url,
              dtb_pull_configured,neo4j_db,milvus_collection,status,provision_state_json,
              owner_token,b_table_count,members_version,created_at,updated_at)
            VALUES ('old','old','','knowledge_only','',false,'sda_old','sda_old_chunks',
              'init_failed','{}','old_owner',0,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
        """)
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT storage_backend,neo4j_db FROM projects").fetchall() == [
            ("legacy", "sda_old")
        ]
