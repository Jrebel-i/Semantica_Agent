"""Tests for empty-database Alembic migration and idempotent restart."""

import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_document_snapshots import kb as kb

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.db.migrate import (
    get_expected_migration_head,
    resolve_migrations_dir,
    run_migrations,
)
from semantica_agent.modules.system.usecases import ensure_bootstrap_state


def test_factory_databases_start_clean_and_only_retain_their_own_writes(migrated_settings_factory):
    """A fresh fixture has a complete schema but no data from another test."""
    for subdir, sha in (("first", "first"), ("second", "other"), ("third", "first")):
        settings, path = migrated_settings_factory(subdir=subdir, git_sha=sha)
        with sqlite3.connect(path) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT git_sha FROM system_state").fetchall() == [(sha,)]
            ((detail,),) = db.execute("SELECT detail FROM system_events").fetchall()
            assert settings.resolved_build_id in detail
            assert db.execute("SELECT count(*) FROM iam_roles").fetchone() == (4,)
            db.execute("DELETE FROM iam_roles")
            db.execute("CREATE TABLE local_only (name TEXT)")
            db.execute("INSERT INTO local_only VALUES (?)", (sha,))

    # Reopening an existing database must upgrade in place without replacing its contents.
    _, path = migrated_settings_factory(subdir="first", git_sha="next")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM local_only").fetchall() == [("first",)]
        assert db.execute("SELECT git_sha FROM system_state").fetchall() == [("next",)]


def assert_mapped_schema(engine):
    """Compare guarantees used by the ORM with the schema produced by real migrations."""
    from sqlalchemy import MetaData, UniqueConstraint

    from semantica_agent.db.base import Base
    from semantica_agent.modules.distillation.evolution_models import ZoneBGrainDeclaration
    from semantica_agent.modules.distillation.synthesis_preview import SynthesisPreview

    schema = MetaData()
    schema.reflect(bind=engine)
    dialect = engine.dialect
    evolution = ZoneBGrainDeclaration.__table__.schema
    if dialect.name == "postgresql":
        schema.reflect(bind=engine, schema=evolution)

    def stored_name(name):
        return name.removeprefix(f"{evolution}.") if dialect.name == "sqlite" else name

    # Synthesis previews are imported lazily, so importing the HTTP app alone misses one table.
    assert SynthesisPreview.__table__.metadata is Base.metadata
    extra = (
        {"alembic_version", "fixture_indexes"} if dialect.name == "sqlite" else {"alembic_version"}
    )
    # ADR 0005 keeps both storage objects during the rollback window.
    extra.add("knowledge_disables")
    assert schema.tables["knowledge_disables"].primary_key.columns.keys() == ["project_id", "ref"]
    assert schema.tables["knowledge_builds"].c.report_json.nullable
    assert schema.tables.keys() == {stored_name(n) for n in Base.metadata.tables} | extra

    def references(table):
        return {
            (
                tuple((c.parent.name, stored_name(c.target_fullname)) for c in key.elements),
                key.ondelete or "NO ACTION",
                key.onupdate or "NO ACTION",
            )
            for key in table.foreign_key_constraints
        }

    storage_aliases = {("chat_runs", "resolved_clarification", "VARCHAR", "TEXT")}
    if dialect.name == "sqlite":
        # 0063 only widens PostgreSQL. SQLite already stores long IDs intact.
        storage_aliases.add(("mcp_service_accounts", "client_id", "VARCHAR(149)", "VARCHAR(128)"))

    def keys(table):
        # Only unconditional unique indexes can stand in for unique constraints.
        return {
            (tuple(c.columns.keys()), True, False)
            for c in table.constraints
            if isinstance(c, UniqueConstraint)
        } | {
            (
                tuple(idx.columns.keys()),
                bool(idx.unique),
                idx.dialect_options[dialect.name]["where"] is not None,
            )
            for idx in table.indexes
        }

    for name, model in Base.metadata.tables.items():
        stored = schema.tables[stored_name(name)]
        assert stored.primary_key.columns.keys() == model.primary_key.columns.keys(), name
        assert references(model) == references(stored), name
        assert keys(model) <= keys(stored), name
        for column in stored.c:
            if column.name not in model.c:
                assert column.nullable or column.server_default is not None, column
        for column in model.c:
            actual = stored.c[column.name]
            assert column.nullable == actual.nullable, column
            expected = column.type.compile(dialect=dialect)
            found = actual.type.compile(dialect=dialect)
            if expected != found:
                assert (name, column.name, expected, found) in storage_aliases, column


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
        assert_mapped_schema(engine)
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


def test_account_index_replays_preserve_existing_sessions(kb):
    from alembic import command
    from test_project_mcp import account, initialize, rpc

    from semantica_agent.db.migrate import build_alembic_config

    client, settings = kb
    cfg = build_alembic_config(settings.database_url)
    older = "0062_per_request_checkpoints"
    headers = initialize(client, account(client)[0])
    before = rpc(client, headers, "tools/list").json()["result"]
    for mark in (False, True, False):
        # A stamp back also simulates interrupted DDL after creating the index.
        if mark:
            command.stamp(cfg, older)
        else:
            command.downgrade(cfg, older)
        # Resume the current application only after restoring its complete schema.
        command.upgrade(cfg, "head")
        with client.app.state.engine.connect() as db:
            keys = db.exec_driver_sql("PRAGMA index_xinfo(ix_mcp_service_accounts_owner_page)")
            assert [(r[2], r[3]) for r in keys if r[5]] == [
                ("owner_user_id", 0),
                ("created_at", 1),
                ("sa_id", 1),
            ]
            keys = db.exec_driver_sql("PRAGMA index_xinfo(ix_iam_users_directory)")
            assert [(r[2], r[3]) for r in keys if r[5]] == [("created_at", 1), ("username", 0)]
            assert not db.exec_driver_sql("PRAGMA foreign_key_check").all()
        assert rpc(client, headers, "tools/list").json()["result"] == before


def test_service_account_offline_postgresql_ddl():
    import io

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    cfg = build_alembic_config("postgresql+psycopg:///db")
    older, current = "0062_per_request_checkpoints", "0064_user_directory"
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, f"{older}:{current}", sql=True)
    up = cfg.output_buffer.getvalue()
    assert "ALTER COLUMN client_id TYPE VARCHAR(149)" in up
    assert "CREATE INDEX IF NOT EXISTS ix_mcp_service_accounts_owner_page" in up
    assert "(owner_user_id, created_at DESC, sa_id DESC)" in up
    assert "CREATE INDEX IF NOT EXISTS ix_iam_users_directory" in up
    assert "(created_at DESC, username)" in up
    cfg.output_buffer = io.StringIO()
    command.downgrade(cfg, f"{current}:{older}", sql=True)
    down = cfg.output_buffer.getvalue()
    assert "ALTER COLUMN client_id TYPE VARCHAR(128)" in down
    assert "DROP INDEX IF EXISTS ix_mcp_service_accounts_owner_page" in down
    assert "DROP INDEX IF EXISTS ix_iam_users_directory" in down


def test_installed_head_revalidates_additions_edits_deletions_and_config(tmp_path, monkeypatch):
    from semantica_agent.db import migrate

    root = tmp_path / "migrations"
    versions = root / "versions"
    versions.mkdir(parents=True)
    monkeypatch.setattr(migrate, "resolve_migrations_dir", lambda path=None: path or root)
    calls = []
    load = migrate.ScriptDirectory.get_heads

    def observed(script):
        calls.append(script.dir)
        return load(script)

    monkeypatch.setattr(migrate.ScriptDirectory, "get_heads", observed)

    def revision(path, name, parent=None):
        path.write_text(f"revision={name!r}\ndown_revision={parent!r}\n", encoding="utf-8")

    first, second = versions / "a.py", versions / "b.py"
    with pytest.raises(RuntimeError, match="exactly 1"):
        get_expected_migration_head()
    revision(first, "first")
    assert get_expected_migration_head() == get_expected_migration_head() == "first"
    assert len(calls) == 2
    revision(second, "other")
    with pytest.raises(RuntimeError, match="exactly 1"):
        get_expected_migration_head()
    revision(second, "second", "first")
    assert get_expected_migration_head() == "second"
    second.write_text("raise ValueError('broken revision')", encoding="utf-8")
    with pytest.raises(ValueError, match="broken revision"):
        get_expected_migration_head()
    second.unlink()
    assert get_expected_migration_head() == "first"
    first.unlink()
    with pytest.raises(RuntimeError, match="exactly 1"):
        get_expected_migration_head()
    revision(first, "first_again")
    (tmp_path / "alembic.ini").write_text(
        f"[alembic]\nversion_locations={tmp_path / 'other'}\n", encoding="utf-8"
    )
    other = tmp_path / "other"
    other.mkdir()
    for name in ("other", "revised_external"):
        revision(other / "a.py", name)
        assert get_expected_migration_head() == name


def test_installed_head_reuses_only_identical_sources_even_with_coarse_timestamps(
    tmp_path, monkeypatch
):
    import os
    import sys

    from semantica_agent.db import migrate

    root = tmp_path / "migrations"
    (root / "versions").mkdir(parents=True)
    (tmp_path / "alembic.ini").write_text("[alembic]\nprepend_sys_path = src\n")
    monkeypatch.setattr(migrate, "resolve_migrations_dir", lambda path=None: path or root)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "cache"))
    script = root / "versions/change.py"
    for name in ("first", "other", "third", "first"):
        script.write_text(f"revision={name!r}\ndown_revision=None\n")
        os.utime(script, (1800000000, 1800000000))
        assert get_expected_migration_head() == name
        paths = sys.path.copy()
        assert get_expected_migration_head() == name
        assert paths == sys.path


@pytest.mark.parametrize("directory", ["installed", "explicit", "alternate", "multiple", "nested"])
@pytest.mark.parametrize("mode", ["no-bytecode", "read-only", "replaced-after-check"])
def test_upgrade_uses_the_checked_source_with_an_unwritable_stale_cache(
    tmp_path, monkeypatch, mode, directory
):
    import os
    import py_compile
    import sys

    from semantica_agent.db import migrate

    root = tmp_path / "migrations"
    (root / "versions").mkdir(parents=True)
    shutil.copyfile(resolve_migrations_dir() / "env.py", root / "env.py")
    monkeypatch.setattr(migrate, "resolve_migrations_dir", lambda path=None: path or root)
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "cache"))
    versions = root / "versions"
    options = {"migrations_dir": root} if directory == "explicit" else {}
    parent = None
    if directory in ("alternate", "multiple", "nested"):
        locations = [tmp_path / "other versions"]
        if directory == "multiple":
            parent = "prior"
            locations.append(versions)
            (versions / "change.py").write_text(
                "revision='prior'\ndown_revision=None\ndef upgrade():\n"
                "    from alembic import op\n    op.execute('CREATE TABLE prior (x INTEGER)')\n"
            )
        ini = (Path(__file__).parents[1] / "alembic.ini").read_text()
        (tmp_path / "alembic.ini").write_text(
            "[alembic]\npath_separator=os\n"
            f"version_locations={os.pathsep.join(map(str, locations))}\n"
            f"recursive_version_locations={str(directory == 'nested').lower()}\n"
            + ini[ini.index("[loggers]") :]
        )
        versions = locations[0] / "next" if directory == "nested" else locations[0]
        versions.mkdir(parents=True)
    script = versions / "change.py"

    def install(name):
        script.write_text(
            f"revision={name!r}\ndown_revision={parent!r}\n"
            "def upgrade():\n    from alembic import op\n"
            f"    op.execute('CREATE TABLE {name} (x INTEGER)')\n"
        )
        os.utime(script, (1800000000, 1800000000))

    install("first")
    compiled = Path(
        py_compile.compile(str(script), invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    )
    original = compiled.read_bytes()
    install("other")
    if mode == "replaced-after-check":
        compiled.unlink()
        assert get_expected_migration_head(**options) == "other"
        compiled.write_bytes(original)
    if mode != "read-only":
        monkeypatch.setattr(sys, "dont_write_bytecode", True)
    else:

        def readonly(*args, **kwargs):
            raise PermissionError("read-only cache")

        monkeypatch.setattr(py_compile, "compile", readonly)
    assert get_expected_migration_head(**options) == "other"
    path = tmp_path / "upgraded.db"
    assert run_migrations(f"sqlite:///{path}", **options) == "other"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("other",)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "other" in tables and "first" not in tables
        assert ("prior" in tables) == (directory == "multiple")
    assert compiled.read_bytes() == original
