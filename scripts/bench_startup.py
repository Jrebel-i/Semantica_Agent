"""Run from backend with PYTHONPATH=src:tests python -m pytest -qs ../scripts/bench_startup.py.

Use real SQLite files for the development fixture. The process is already warm.
A fresh process still imports Python packages and reads all migration scripts once.
"""

import sqlite3
from itertools import count

from bench_common import measure
from fastapi.testclient import TestClient
from semantica_agent.app import create_app
from semantica_agent.db.migrate import get_expected_migration_head

pytest_plugins = ("conftest",)


def test_startup(migrated_settings_factory):
    head = get_expected_migration_head()
    names = count()

    def schema():
        return migrated_settings_factory(subdir=str(next(names)))

    def verify_database(pair):
        _, path = pair
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]
            roles = db.execute("SELECT role_id FROM iam_roles ORDER BY role_id").fetchall()
            assert len(roles) == 4 and db.execute("PRAGMA foreign_key_check").fetchone() is None
            assert db.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] == 1
        return roles

    def verify_app(app):
        assert app.state.expected_migration_head == head
        return app.version

    settings, _ = schema()

    def warm_request():
        with TestClient(create_app(settings)) as client:
            response = client.get("/readyz")
            assert response.status_code == 200
            return response.json()["data"]["status"]

    def check_head():
        assert get_expected_migration_head() == head
        return True

    measure("startup/head", check_head)
    measure("startup/app_factory", lambda: create_app(settings), result=verify_app)
    measure("startup/app_and_ready", warm_request)
    measure("startup/isolated_sqlite_fixture", schema, result=verify_database)


def test_cli_startup(tmp_path):
    """Measure a fresh Python process, including argument parsing and exit."""
    import subprocess
    import sys
    from pathlib import Path

    import semantica_agent

    src = Path(semantica_agent.__file__).resolve().parents[1]
    assert src == (Path.cwd() / "src").resolve()
    entry = (
        "import os, sys; sys.argv[0] = 'semantica-init-admin'; "
        "from semantica_agent import cli; "
        "assert os.path.samefile(cli.__file__, os.path.join(os.environ['PYTHONPATH'], "
        "'semantica_agent', 'cli.py')); cli.init_admin_main()"
    )
    env = {
        "HOME": str(tmp_path),
        "PYTHONPATH": str(src),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "bytecode"),
        "COLUMNS": "80",
    }
    for name, args, code, marker in (
        ("help", ["--help"], 0, "--reset-password"),
        ("missing_username", [], 2, "--username"),
        ("empty_stdin", ["--username", "cli", "--password-stdin"], 2, "--password-stdin"),
    ):

        def start(args=args):
            return subprocess.run(
                [sys.executable, "-c", entry, *args],
                check=False,
                input="",
                text=True,
                capture_output=True,
                timeout=60,
                cwd=tmp_path,
                env=env,
            )

        def check(proc, code=code, marker=marker):
            assert proc.returncode == code
            assert marker in (proc.stderr if code else proc.stdout)
            assert not (proc.stdout if code else proc.stderr)
            return proc.returncode, proc.stdout, proc.stderr

        measure("startup/init_admin_" + name, start, result=check)
