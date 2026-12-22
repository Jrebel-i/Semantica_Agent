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


def test_secondary_verifier_migration_recovers_interrupted_ddl(tmp_path):
    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    path = tmp_path / "slots.db"
    cfg = build_alembic_config(f"sqlite:///{path}")
    previous, current = "0060_chat_session_pin", "0061_secondary_verify_model"
    command.upgrade(cfg, previous)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO platform_model_configs (config_id, base_url, default_distill_model, "
            "default_verify_model, version, created_at, updated_at) VALUES "
            "('default', '', 'primary', 'first', 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    for expected in ("", "second"):
        command.upgrade(cfg, current)
        with sqlite3.connect(path) as db:
            assert db.execute(
                "SELECT secondary_verify_model FROM platform_model_configs"
            ).fetchone() == (expected,)
            db.execute("UPDATE platform_model_configs SET secondary_verify_model='second'")
        if not expected:
            command.stamp(cfg, previous)
    for _ in range(2):
        command.stamp(cfg, current)
        command.downgrade(cfg, previous)
        with sqlite3.connect(path) as db:
            assert "secondary_verify_model" not in {
                r[1] for r in db.execute("PRAGMA table_info(platform_model_configs)")
            }
            assert db.execute(
                "SELECT default_verify_model, version FROM platform_model_configs"
            ).fetchone() == ("first", 3)


def test_secondary_verifier_postgresql_offline_sql_is_idempotent():
    import io

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    up_buf = io.StringIO()
    up_cfg = build_alembic_config("postgresql+psycopg://user:pass@localhost/db")
    up_cfg.output_buffer = up_buf
    command.upgrade(up_cfg, "0060_chat_session_pin:0061_secondary_verify_model", sql=True)
    assert "ADD COLUMN IF NOT EXISTS secondary_verify_model" in up_buf.getvalue()

    down_buf = io.StringIO()
    down_cfg = build_alembic_config("postgresql+psycopg://user:pass@localhost/db")
    down_cfg.output_buffer = down_buf
    command.downgrade(down_cfg, "0061_secondary_verify_model:0060_chat_session_pin", sql=True)
    assert "DROP COLUMN IF EXISTS secondary_verify_model" in down_buf.getvalue()


def test_per_request_checkpoints_recover_partial_ddl(tmp_path):
    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    path = tmp_path / "checkpoints.db"
    cfg = build_alembic_config(f"sqlite:///{path}")
    previous, current = "0061_secondary_verify_model", "0062_per_request_checkpoints"
    command.upgrade(cfg, previous)
    assert get_expected_migration_head() == current
    for _ in range(2):
        command.stamp(cfg, previous)
        command.upgrade(cfg, current)
        with sqlite3.connect(path) as db:
            columns = {
                r[1]: r[4] for r in db.execute("PRAGMA table_info(distillation_map_batches)")
            }
            assert columns["protocol_version"] == "'legacy'" and columns["request_ids"] == "'[]'"
            assert {"group_digest", "candidate_digest", "role", "repair_round"} <= columns.keys()
            assert "continuation_count" in {
                r[1] for r in db.execute("PRAGMA table_info(distillation_synthesis_runs)")
            }
            assert [
                r[2] for r in db.execute("PRAGMA index_info(ix_zone_a_migration_calls_lookup)")
            ] == ["task_id", "batch_number", "stage", "role", "request_sha256"]
            db.execute("DROP INDEX ix_zone_a_migration_calls_lookup")
            db.execute("ALTER TABLE distillation_map_batches DROP COLUMN role")
    for _ in range(2):
        command.stamp(cfg, current)
        command.downgrade(cfg, previous)
        with sqlite3.connect(path) as db:
            assert not db.execute("PRAGMA table_info(zone_a_migration_calls)").fetchall()
            assert "request_ids" not in {
                r[1] for r in db.execute("PRAGMA table_info(distillation_map_batches)")
            }


def test_per_request_postgresql_offline_sql_is_idempotent():
    import io

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    cfg = build_alembic_config("postgresql+psycopg:///db")
    previous, current = "0061_secondary_verify_model", "0062_per_request_checkpoints"
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{previous}:{current}", sql=True)
    up = cfg.output_buffer.getvalue()
    cfg.output_buffer = io.StringIO()
    command.downgrade(cfg, f"{current}:{previous}", sql=True)
    down = cfg.output_buffer.getvalue()
    assert up.count("ADD COLUMN IF NOT EXISTS") == down.count("DROP COLUMN IF EXISTS") == 7
    for kind, name in (
        ("TABLE", "zone_a_migration_calls"),
        ("INDEX", "ix_zone_a_migration_calls_lookup"),
    ):
        assert f"CREATE {kind} IF NOT EXISTS {name}" in up
        assert f"DROP {kind} IF EXISTS {name}" in down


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
