"""Run with python deploy/verification/test_production.py as a non-root Linux user.

Needs local uv caches, Python 3.12, Git and a Vite build in web/dist (override with
SEMANTICA_TEST_WEB_DIST). Set SEMANTICA_TEST_REDIS_SERVER to a local executable
for the optional private broker and worker restart check. No image build or cluster.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _probe_runtime():
    """Runs under the new interpreter with -I, without the controller's import paths."""
    from importlib.util import find_spec

    import kombu.transport.redis
    from semantica_agent.modules.jobs.celery_app import create_celery_app
    from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter

    assert all(find_spec(name) is None for name in ("httpx", "pytest", "hypothesis", "ruff", "z3"))
    worker = create_celery_app()
    assert "semantica.execute_job" in worker.tasks
    assert isinstance(worker.connection_for_read().transport, kombu.transport.redis.Transport)
    with tempfile.TemporaryDirectory() as tmp:
        repo = ZoneCGitAdapter(Path(tmp) / "project")
        path = "ontology/example.ontology.yaml"
        head = None
        for title in ("初稿", "改稿"):
            body = f"title: {title}\n"
            sha, parent = repo.commit_files_atomically(
                files=[(path, body)],
                expected_head=head or "empty_tree",
                commit_message=title,
                trailers={},
            )
            assert parent == head and repo.read_tree(sha) == {path: body}
            head = sha
    print(
        f"Redis transport, worker registration and temporary Git writes passed, uid={os.geteuid()}"
    )


def test_production_runtime():
    """#18, #76, #108. Dependencies survive source changes and real entry points load."""
    assert os.geteuid() != 0, "Run this check under an ordinary user to cover non-root Git writes"
    source = ROOT / "backend"
    web = Path(os.environ.get("SEMANTICA_TEST_WEB_DIST", ROOT / "web/dist")).resolve()
    assert (web / "build-meta.json").is_file(), "Provide a Vite build in SEMANTICA_TEST_WEB_DIST"
    redis = os.environ.get("SEMANTICA_TEST_REDIS_SERVER")
    if redis is not None:
        assert Path(redis).is_absolute() and Path(redis).is_file() and os.access(redis, os.X_OK), (
            "SEMANTICA_TEST_REDIS_SERVER needs an absolute path to an executable"
        )
    with tempfile.TemporaryDirectory(prefix="semantica-prod-") as tmp:
        root = Path(tmp)
        back = root / "backend"
        back.mkdir()
        venv = back / ".venv"
        python = venv / "bin/python"
        for name in ("uv.lock", "pyproject.toml"):
            shutil.copy2(source / name, back)
        # Preserve only the caller's local uv installation and cache locations during sync.
        paths = (
            "PATH",
            "HOME",
            "UV_CACHE_DIR",
            "UV_PYTHON_INSTALL_DIR",
            "XDG_CACHE_HOME",
            "XDG_DATA_HOME",
        )
        installer = {key: os.environ[key] for key in paths if key in os.environ}
        installer.update(UV_PROJECT_ENVIRONMENT=str(venv), UV_LINK_MODE="copy")
        env = {
            "PATH": f"{venv}/bin:{os.defpath}",
            "HOME": tmp,
            "TMPDIR": tmp,
            "KUBECONFIG": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHON_BIN": str(python),
        }

        def run(*cmd, **kwargs):
            return subprocess.check_output(cmd, cwd=back, env=env | kwargs, text=True).strip()

        def sync(*args):
            subprocess.run(
                ["uv", "sync", "--offline", "--frozen", "--no-dev", "--python", "3.12", *args],
                cwd=back,
                env=installer,
                check=True,
            )
            return run(
                python,
                "-I",
                "-c",
                "from importlib.metadata import distributions; "
                "print(sorted((d.name, d.version) for d in distributions() "
                "if d.name != 'semantica-agent'))",
            )

        locked = sync("--no-install-project")
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(source / "src", back / "src", ignore=ignore)
        installed = sync()
        assert installed == locked

        shutil.copy2(source / "alembic.ini", back)
        shutil.copytree(source / "migrations", back / "migrations", ignore=ignore)
        dist = shutil.copytree(web, root / "dist")
        manifest = json.loads((dist / "build-meta.json").read_text())
        release = {key.upper(): manifest[key] for key in ("app_version", "git_sha", "build_id")}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            host, port = sock.getsockname()
        env.update(
            SEMANTICA_APP_ENV="test",
            SEMANTICA_HOST=host,
            SEMANTICA_PORT=str(port),
            SEMANTICA_STATIC_DIR=str(dist),
            SEMANTICA_REQUIRE_STATIC_DIR="true",
            SEMANTICA_DATABASE_URL=f"sqlite:///{root / 'db.sqlite3'}",
            **{"SEMANTICA_" + key: value for key, value in release.items()},
        )
        print(run(python, "-I", Path(__file__).resolve(), "--probe-runtime"))
        scripts = ROOT / "deploy/scripts"
        head = run(
            "bash",
            "-c",
            'source "$0"; resolve_expected_migration_head "$1"',
            scripts / "lib.sh",
            root,
        )
        migration = run(venv / "bin/semantica-migrate")
        assert migration.endswith(" " + head)
        if redis is not None:
            subprocess.run(
                [python, "-I", Path(__file__).with_name("broker_probe.py").resolve(), redis],
                cwd=back,
                env=env,
                check=True,
            )
        with subprocess.Popen([venv / "bin/semantica-serve"], cwd=back, env=env) as server:
            try:
                deadline = time.monotonic() + 60
                while True:
                    assert server.poll() is None and time.monotonic() < deadline
                    try:
                        with socket.create_connection((host, port), timeout=1):
                            break
                    except OSError:
                        time.sleep(0.1)
                report = json.loads(
                    run(
                        "bash",
                        scripts / "smoke.sh",
                        TEST_URL=f"http://{host}:{port}",
                        EXPECTED_MIGRATION_HEAD=head,
                        **{"EXPECTED_" + key: value for key, value in release.items()},
                    )
                )
                assert report["status"] == "passed" and len(report["checked_routes"]) == 6
                assert report["verified_assets"] == len(manifest["entry_files"])
                print(json.dumps(report, sort_keys=True))
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()

        # A change to project code must be visible after sync without changing dependency versions.
        init = back / "src/semantica_agent/__init__.py"
        with init.open("a", encoding="utf-8") as stream:
            stream.write("\nproduction_probe = 'updated'\n")
        rebuilt = sync()
        assert rebuilt == installed
        assert (
            run(python, "-I", "-c", "import semantica_agent as s; print(s.production_probe)")
            == "updated"
        )
        print("Dependencies unchanged after the project source update")


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe-runtime"]:
        _probe_runtime()
    else:
        test_production_runtime()
