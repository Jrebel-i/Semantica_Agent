"""Tests for empty-database Alembic migration and idempotent restart."""

import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.db.migrate import (
    get_expected_migration_head,
    resolve_migrations_dir,
    run_migrations,
)
from semantica_agent.modules.system.usecases import ensure_bootstrap_state


def test_empty_db_migrates_to_single_head_and_restarts_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_init.sqlite3"
    database_url = f"sqlite:///{db_path}"
    settings = Settings(
        app_env="test",
        app_version="0.1.0",
        git_sha="sha001",
        database_url=database_url,
    )

    head_first = run_migrations(database_url)
    head_second = run_migrations(database_url)
    assert head_first == head_second == get_expected_migration_head()

    engine = create_db_engine(database_url)
    try:
        ensure_bootstrap_state(engine, settings)
        ensure_bootstrap_state(engine, settings)
    finally:
        engine.dispose()

    # Restarting the FastAPI app twice must not duplicate system_state or alembic_version rows.
    for sha in ("sha001", "sha002"):
        restart_settings = Settings(
            app_env="test",
            app_version="0.1.0",
            git_sha=sha,
            database_url=database_url,
        )
        with TestClient(create_app(restart_settings)) as client:
            resp = client.get("/readyz")
            assert resp.status_code == 200

    with sqlite3.connect(db_path) as conn:
        alembic_rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        system_rows = conn.execute("SELECT key, app_version, git_sha FROM system_state").fetchall()
        bootstrap_events = conn.execute(
            "SELECT id, project_id, category FROM system_events WHERE id = 'evt_bootstrap_0001'"
        ).fetchall()

    assert alembic_rows == [(head_first,)]
    assert system_rows == [("bootstrap", "0.1.0", "sha002")]
    assert bootstrap_events == [("evt_bootstrap_0001", "platform", "bootstrap")]


def test_multiple_migration_heads_rejected(tmp_path: Path) -> None:
    migrations_copy = tmp_path / "migrations"
    shutil.copytree(resolve_migrations_dir(), migrations_copy)

    # Inject a second divergent head revision without down_revision.
    (migrations_copy / "versions" / "0002_divergent_branch.py").write_text(
        'revision = "0002_divergent"\n'
        "down_revision = None\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade():\n    pass\n"
        "def downgrade():\n    pass\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="Expected exactly 1 Alembic migration head"):
        get_expected_migration_head(migrations_dir=migrations_copy)
