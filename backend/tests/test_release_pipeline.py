"""Tests for S14.1 container buildfiles, K8s manifests, and SSH release scripts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import product
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from deploy.verification.scenario_environment import browser_environment, local_environment

import semantica_agent
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.db.migrate import get_expected_migration_head, run_migrations
from semantica_agent.modules.system.models import SystemState
from semantica_agent.modules.system.usecases import ensure_bootstrap_state

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy"
SCRIPTS_DIR = DEPLOY_DIR / "scripts"
APP_DIGEST_VALID = "registry.example.invalid/semantica/semantica-agent@sha256:" + ("a" * 64)
RUNNER_DIGEST_VALID = "registry.example.invalid/semantica/semantica-agent-runner@sha256:" + (
    "b" * 64
)
PREVIOUS_APP = APP_DIGEST_VALID.replace("a" * 64, "0" * 64)
PREVIOUS_RUNNER = RUNNER_DIGEST_VALID.replace("b" * 64, "1" * 64)


def _previous_items():
    for name in ("deployment-api", "deployment-worker", "configmap"):
        text = (DEPLOY_DIR / "k8s/base" / f"{name}.yaml").read_text()
        text = text.replace("__APP_IMAGE_DIGEST__", PREVIOUS_APP)
        yield yaml.safe_load(text.replace("__RUNNER_IMAGE_DIGEST__", PREVIOUS_RUNNER))


def _previous_response(tools, items):
    # Explicit names with --ignore-not-found produce zero bytes if every GET is 404.
    body = json.dumps({"kind": "List", "items": items}) if items else ""
    (tools / "previous.json").write_text(body)
    # The benchmark baseline used containers[0], even when a sidecar came first.
    api = next((item for item in items if item["metadata"]["name"] == "semantica-api"), None)
    image = api["spec"]["template"]["spec"]["containers"][0]["image"] if api else ""
    (tools / "previous-api").write_text(image)


def _script(name: str, env: dict[str, str], **overrides: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPTS_DIR / name)], env=env | overrides, capture_output=True, text=True
    )


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in ("APP_VERSION", "BUILD_ID", "RELEASE_SNAPSHOT", "TARGET_COMMIT", "RUN_ID"):
        env.pop(name, None)
    env.update(
        {
            "CLUSTER_CONTEXT": "test-cluster-ctx",
            "APP_NAMESPACE": "semantica-agent-test",
            "BUILD_HOST": "builder@build.example.invalid",
            "DEPLOY_HOST": "deployer@deploy.example.invalid",
            "IMAGE_REGISTRY": "registry.example.invalid/semantica",
            "APP_IMAGE_NAME": "semantica-agent",
            "RUNNER_IMAGE_NAME": "semantica-agent-runner",
            "TEST_DOMAIN": "semantica-test.example.invalid",
            "PYTHON_BIN": sys.executable,
            "REPO_ROOT": str(REPO_ROOT),
        }
    )
    if extra:
        env.update(extra)
    return env


def _install_fake_toolchain(
    bin_dir: Path,
    *,
    fail_remote_docker: bool = False,
    fail_cluster: bool = False,
    fail_migration_job: bool = False,
    fail_runtime_job: bool = False,
    missing_secret: bool = False,
    build_app_digest: str = APP_DIGEST_VALID,
    build_runner_digest: str = RUNNER_DIGEST_VALID,
    pod_image_digest: str | None = None,
    missing_role: str | None = None,
) -> tuple[Path, Path]:
    (bin_dir / "state").mkdir(parents=True, exist_ok=True)

    def shim(name, commands):
        path = bin_dir / name
        path.write_text('#!/usr/bin/env bash\nset -eu\ncd "${0%/*}"\n' + commands)
        path.chmod(0o755)

    shim(
        "docker",
        "echo called >> local_docker_called.marker\necho 'LOCAL DOCKER FORBIDDEN' >&2\nexit 99\n",
    )
    shim("scp", 'echo "SCP $*" >> invocations.log\n')

    image_id = build_app_digest if pod_image_digest is None else pod_image_digest
    rows = []
    for role in ("api", "worker"):
        if role != missing_role:
            labels = {"app.kubernetes.io/component": role}
            main = {
                "name": role,
                "ready": True,
                "imageID": "docker-pullable://" + image_id,
            }
            rows.append(
                {
                    "metadata": {"name": role, "labels": labels},
                    "status": {"containerStatuses": [main]},
                }
            )
    _previous_response(bin_dir, list(_previous_items()))
    (bin_dir / "pods.json").write_text(json.dumps({"items": rows}))
    (bin_dir / "images").write_text(
        f"APP_IMAGE_DIGEST={build_app_digest}\nRUNNER_IMAGE_DIGEST={build_runner_digest}\n"
    )

    # Match command text but never execute it. Real git and the HTTP server stay in the loop.
    shim(
        "ssh",
        f"""
while [[ $1 == -o ]]; do shift 2; done
host=$1
shift
echo "SSH $host :: $*" >> invocations.log
case "$*" in
  *"docker version"*)
    if [[ "$*" == *--format* ]]; then echo 27.3.1; fi
    exit {int(fail_remote_docker)} ;;
  *"docker build"*"APP_IMAGE_DIGEST="*) cat images ;;
  *"cluster-info"*) exit {int(fail_cluster)} ;;
  *"get deployment/semantica-api deployment/semantica-worker configmap/semantica-app-config "*)
    [[ "$*" == *"--ignore-not-found -o json" ]] || exit 2
    cat previous.json
    if [[ -e state/previous_error ]]; then echo omitted-detail >&2; exit 1; fi ;;
  *"get deployment semantica-api"*)
    if [[ ! -e state/previous_error ]]; then cat previous-api; fi ;;
  *"get secret semantica-app-secrets"*) exit {int(missing_secret)} ;;
  *" get job "*)
    file=state/migrate
    if [[ "$*" == *semantica-check-* ]]; then file=state/check; fi
    if [[ -e $file ]]; then echo "job:$(<"$file")"; fi ;;
  *"apply -f"*"migration-job.yaml"*) echo 1 > state/migration_applied ;;
  *"wait --for=condition=complete"*"job/semantica-check-"*) exit {int(fail_runtime_job)} ;;
  *"wait --for=condition=complete"*) exit {int(fail_migration_job)} ;;
  *" diff -k "*) echo 'Deployment/semantica-api changed'; exit 1 ;;
  *" apply -k "*) echo 1 > state/deployments_applied ;;
  *"get pods "*" -o json"*) cat pods.json ;;
esac
""",
    )
    return bin_dir / "invocations.log", bin_dir / "local_docker_called.marker"


@contextmanager
def _live_uvicorn_server(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
    *,
    app_version: str = "0.1.0",
    git_sha: str = "abc1234",
    archive_migrations: bool = False,
) -> tuple[str, Path, str]:
    assets = {"assets/index-1234.js": b"console.log(42);", "assets/styles.css": b"body{}"}
    bundle_hash = hashlib.sha256(b"".join(k.encode() + v for k, v in assets.items())).hexdigest()[
        :12
    ]
    dist_dir = static_dist_factory(
        app_version=app_version,
        git_sha=git_sha,
        bundle_hash=bundle_hash,
    )
    for name, content in assets.items():
        (dist_dir / name).write_bytes(content)
    manifest = dist_dir / "build-meta.json"
    meta = json.loads(manifest.read_text())
    meta["entry_files"] = list(assets)
    manifest.write_text(json.dumps(meta))
    (dist_dir / "index.html").write_text(
        (
            "<!doctype html><html><head>"
            f'<meta name="semantica-app-version" content="{app_version}" />'
            f'<meta name="semantica-bundle-hash" content="{bundle_hash}" />'
            f"<script>window.__SEMANTICA_BUILD__ = {json.dumps(meta)};</script>"
            '<script type="module" src="/assets/index-1234.js"></script>'
            '<link rel="stylesheet" href="/assets/styles.css">'
            "</head><body><div id='root'></div></body></html>"
        ),
        encoding="utf-8",
    )
    # Use the same isolated settings for the parent and child. A fresh cwd excludes .env.
    with local_environment(dist_dir.parent) as isolated:
        if archive_migrations:
            # release.sh deploys a commit. Pending migrations belong only to the standalone smoke.
            archive = subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "archive", git_sha, "backend/migrations"]
            )
            subprocess.run(["tar", "-xf", "-", "-C", dist_dir.parent], input=archive, check=True)
            isolated.setenv("SEMANTICA_MIGRATIONS_DIR", str(dist_dir.parent / "backend/migrations"))
        settings, db_path = migrated_settings_factory(
            static_dir=dist_dir, app_version=app_version, git_sha=git_sha
        )
        env = os.environ.copy()
    port = _unused_tcp_port()
    env.update(
        {
            "PYTHONPATH": str(Path(semantica_agent.__file__).resolve().parents[1]),
            "SEMANTICA_APP_ENV": "test",
            "SEMANTICA_APP_VERSION": app_version,
            "SEMANTICA_GIT_SHA": git_sha,
            "SEMANTICA_DATABASE_URL": settings.database_url,
            "SEMANTICA_STATIC_DIR": str(dist_dir),
            "SEMANTICA_REQUIRE_STATIC_DIR": "true",
            "SEMANTICA_HOST": "127.0.0.1",
            "SEMANTICA_PORT": str(port),
        }
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from semantica_agent.cli import serve_main; serve_main()",
        ],
        cwd=dist_dir.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"Live test server exited early: {out}")
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.15)
        else:
            raise TimeoutError("Timed out waiting for local uvicorn server")
        yield base_url, db_path, get_expected_migration_head(settings.migrations_dir)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize(
    ("revisions", "head"),
    [
        ([("a", None), ("b", "a")], "b"),
        ([("d", ("c", "b")), ("b", "a"), ("c", "a"), ("a", None)], "d"),
        ([("a", None), ("b", "a"), ("c", "a")], None),
        ([("b", "missing")], None),
        ([("a", None), ("a", None)], None),
        ([("a", "b"), ("b", "a"), ("tip", "b")], None),
    ],
)
def test_release_requires_a_unique_tip_over_complete_acyclic_revisions(tmp_path, revisions, head):
    versions = tmp_path / "backend/migrations/versions"
    versions.mkdir(parents=True)
    for index, (revision, parents) in enumerate(revisions):
        (versions / f"{index}.py").write_text(
            f"revision: str = {revision!r}\ndown_revision = {parents!r}\n"
        )
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$0"; resolve_expected_migration_head "$1"',
            str(SCRIPTS_DIR / "lib.sh"),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (head is not None), revisions
    assert result.stdout.strip() == (head or "")
    if head:
        assert head == get_expected_migration_head(versions.parent)


@pytest.mark.parametrize(
    ("filename", "content", "valid"),
    [
        ("next.py", "revision='next'", False),
        ("next.py", "revision='next'\ndown_revision: str | None", False),
        ("next.py", "# no revision metadata", False),
        ("next.py", "revision='next'\ndown_revision=None", True),
        ("__init__.py", "", True),
        ("__init__.py", "revision='ignored'\ndown_revision=None", True),
        (".#backup.py", "revision='ignored'\ndown_revision=None", True),
    ],
)
def test_static_preflight_recognizes_the_same_revision_files_as_alembic(
    tmp_path, filename, content, valid
):
    from alembic.util import CommandError
    from deploy.scripts.migration_head import read_revisions, unique_head

    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / filename).write_text(content)
    if filename != "next.py" or content.startswith("#"):
        (versions / "real.py").write_text("revision='real'\ndown_revision=None")
    if valid:
        assert unique_head(read_revisions(versions)) == get_expected_migration_head(tmp_path)
    else:
        with pytest.raises((AttributeError, CommandError)):
            get_expected_migration_head(tmp_path)
        with pytest.raises(ValueError):
            read_revisions(versions)


def test_single_head_matches_reachability_on_small_graphs():
    """Every revision must be reachable from the unique tip on an acyclic parent path."""
    from deploy.scripts.migration_head import unique_head

    nodes = "abc"
    parents = [
        [key for key, keep in zip(nodes + "?", mask, strict=True) if keep]
        for mask in product((False, True), repeat=4)
    ]

    def reach(graph, node, path=()):
        if node in path or node not in graph:
            return set()
        seen = {node}
        for parent in graph[node]:
            branch = reach(graph, parent, (*path, node))
            if not branch:
                return set()
            seen.update(branch)
        return seen

    accepted = 0
    for edges in product(parents, repeat=3):
        graph = dict(zip(nodes, edges, strict=True))
        tips = [node for node in nodes if reach(graph, node) == graph.keys()]
        if len(tips) == 1:
            assert unique_head(graph) == tips[0], graph
            accepted += 1
        else:
            with pytest.raises(ValueError):
                unique_head(graph)
    assert accepted == 15


def test_image_references_require_immutable_tags_and_exact_digests():
    # #18. Registry ports are unrelated to tags on the final path component.
    cases = {}
    for registry, leaf, length in product(
        ("registry.invalid", "registry.invalid:5000"),
        ("app", "app:v1", "app:latest", ""),
        (63, 64, 65),
    ):
        cases[f"{registry}/{leaf}@sha256:" + "a" * length] = leaf == "app" and length == 64
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$0"; for ref; do if validate_image_digest "$ref"; '
            "then echo 1; else echo 0; fi; done",
            str(SCRIPTS_DIR / "lib.sh"),
            *cases,
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    assert result.stdout.splitlines() == ["1" if ok else "0" for ok in cases.values()]


@pytest.mark.parametrize(
    "host,peer,own", list(product(("first", "second"), (False, True), (None, "busy", "pong")))
)
def test_worker_probe_requires_a_pong_from_the_current_worker(monkeypatch, host, peer, own):
    """#18. Another ready worker cannot make a new replica ready."""
    worker = yaml.safe_load((DEPLOY_DIR / "k8s/base/deployment-worker.yaml").read_text())
    container = worker["spec"]["template"]["spec"]["containers"][0]
    command = container["readinessProbe"]["exec"]["command"]
    assert command[:2] == ["python", "-c"]
    name = f"celery@{host}"
    replies = [{"celery@other": {"ok": "pong"}}] if peer else []
    if own:
        replies.append({name: {"ok": own}})

    def ping(*, destination, timeout):
        assert destination == [name]
        assert 0 < timeout < container["readinessProbe"]["timeoutSeconds"]
        return replies

    monkeypatch.setattr(socket, "gethostname", lambda: host)
    mock = SimpleNamespace(
        create_celery_app=lambda: SimpleNamespace(control=SimpleNamespace(ping=ping))
    )
    monkeypatch.setitem(sys.modules, "semantica_agent.modules.jobs.celery_app", mock)
    with pytest.raises(SystemExit) as exit_code:
        exec(command[2], {})
    assert (exit_code.value.code == 0) == (own == "pong")


@pytest.mark.parametrize("env,dotenv", [(True, False), (False, True), (True, True)])
def test_browser_fixture_does_not_start_sandbox_maintenance(
    tmp_path, monkeypatch, migrated_settings_factory, env, dotenv
):
    """#76. Exercise the same Settings + TestClient startup as the PostgreSQL fixture."""
    from fastapi.testclient import TestClient

    from semantica_agent.app import create_app
    from semantica_agent.modules.chat.sandbox import PodSandbox

    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.upper().startswith("SEMANTICA_"):
            monkeypatch.delenv(key)
    for name in ("initdb", "pg_ctl", "psql"):
        (tmp_path / name).symlink_to(sys.executable)
    monkeypatch.setenv("SEMANTICA_TEST_PG_BIN", str(tmp_path))
    config = json.dumps(
        {
            "context": "fake",
            "namespace": "run",
            "app_namespace": "app",
            "image": RUNNER_DIGEST_VALID,
        }
    )
    if env:
        monkeypatch.setenv("SEMANTICA_CHAT_SANDBOX", config)
    if dotenv:
        (tmp_path / ".env").write_text(f"SEMANTICA_CHAT_SANDBOX='{config}'\n")
    monkeypatch.setenv("GIT_DIR", "inherited")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KUBECONFIG", "inherited")
    maintain = AsyncMock()
    monkeypatch.setattr(PodSandbox, "maintain", maintain)

    home = tmp_path / "clean"
    home.mkdir()
    with browser_environment(home):
        settings, _ = migrated_settings_factory()
        with TestClient(create_app(settings)):
            assert settings.chat_sandbox is None
        maintain.assert_not_called()
        assert Path.home() == home and os.environ["KUBECONFIG"] == os.devnull
        assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1" and "GIT_DIR" not in os.environ
        assert Path(os.environ["XDG_CONFIG_HOME"]) == home / ".config"
        assert Path(os.environ["SEMANTICA_TEST_PG_BIN"]) == tmp_path

    assert os.environ["GIT_DIR"] == os.environ["KUBECONFIG"] == "inherited"
    # Verify the injected configuration would really start maintenance without isolation.
    with TestClient(create_app(Settings(app_env="test", database_url=settings.database_url))):
        maintain.assert_called_once()


def test_browser_fixture_rejects_missing_or_nonexecutable_tools(tmp_path, monkeypatch):
    for name in ("initdb", "pg_ctl", "psql"):
        (tmp_path / name).touch()
    for directory in ("", ".", str(tmp_path)):
        monkeypatch.setenv("SEMANTICA_TEST_PG_BIN", directory)
        with pytest.raises(pytest.fail.Exception, match="SEMANTICA_TEST_PG_BIN"):
            with browser_environment(tmp_path):
                pytest.fail("Invalid PostgreSQL tools were accepted")


def test_scripts_pass_bash_syntax_check() -> None:
    scripts = sorted(SCRIPTS_DIR.glob("*.sh"))
    assert len(scripts) >= 7
    for script in scripts:
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script.name} syntax error: {proc.stderr}"


def test_dockerfiles_have_no_latest_tags_and_run_as_non_root() -> None:
    app_dockerfile = (DEPLOY_DIR / "app" / "Dockerfile").read_text(encoding="utf-8")
    runner_dockerfile = (DEPLOY_DIR / "runner" / "Dockerfile").read_text(encoding="utf-8")

    for content in (app_dockerfile, runner_dockerfile):
        assert ":latest" not in content
        assert ".env" not in content
        assert "SEMANTICA_APP_VERSION" in content
        assert "SEMANTICA_GIT_SHA" in content
        assert re.search(r"^USER\s+1000\d+:1000\d+$", content, flags=re.MULTILINE)

    assert "pnpm install --frozen-lockfile" in app_dockerfile
    assert "uv sync --frozen --no-dev --python 3.12" in app_dockerfile
    assert 'CMD ["semantica-serve"]' in app_dockerfile


def test_preflight_and_release_reject_missing_targets_and_legacy_namespaces(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    log_path, _ = _install_fake_toolchain(bin_dir)
    env = _base_env({"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"})

    for target in (
        "APP_NAMESPACE",
        "CLUSTER_CONTEXT",
        "BUILD_HOST",
        "DEPLOY_HOST",
        "TEST_DOMAIN",
        "IMAGE_REGISTRY",
        "APP_IMAGE_NAME",
        "RUNNER_IMAGE_NAME",
    ):
        missing_env = env.copy()
        del missing_env[target]
        res_missing = _script("preflight.sh", missing_env)
        assert res_missing.returncode != 0 and target in res_missing.stderr

    # Legacy or system namespaces must be rejected before invoking SSH.
    for forbidden_ns in ("default", "kube-system", "semantica-dataagent", "dataagent"):
        res_ns = _script("preflight.sh", env, APP_NAMESPACE=forbidden_ns)
        assert res_ns.returncode != 0
        assert "Forbidden target namespace" in res_ns.stderr

    # Scheme in TEST_DOMAIN is rejected.
    res_domain = _script(
        "preflight.sh", env, TEST_DOMAIN="https://semantica-test.example.invalid/path"
    )
    assert res_domain.returncode != 0
    assert "TEST_DOMAIN" in res_domain.stderr
    assert not log_path.exists()


@pytest.fixture
def previous_preflight(tmp_path):
    tools = tmp_path / "bin"
    log, docker = _install_fake_toolchain(tools)
    versions = tmp_path / "backend/migrations/versions"
    versions.mkdir(parents=True)
    (versions / "first.py").write_text("revision='one'\ndown_revision=None")
    env = _base_env(
        {
            "PATH": f"{tools}:{os.defpath}",
            "RELEASE_SNAPSHOT": str(tmp_path),
            "REPORT_DIR": str(tmp_path),
            "APP_VERSION": "1.0",
            "RUN_ID": "trial-7",
        }
    )
    for command in ("ssh", "scp", "docker"):
        assert shutil.which(command, path=env["PATH"]) == str(tools / command)

    def run(items):
        _previous_response(tools, items)
        result = _script("preflight.sh", env)
        assert result.returncode == 0, result.stderr
        assert not docker.exists()
        assert all(
            word not in log.read_text() for word in (" apply ", " build ", " delete ", "get secret")
        )
        report = (tmp_path / "preflight.json").read_text()
        assert "omitted-detail" not in report + result.stderr + result.stdout
        return json.loads(report)

    return run


@pytest.mark.parametrize("api,worker,config", list(product((False, True), repeat=3)))
def test_previous_images_preserve_every_available_component(
    previous_preflight, api, worker, config
):
    mask = (api, worker, config)
    items = [item for keep, item in zip(mask, _previous_items(), strict=True) if keep]
    row = previous_preflight(items[::-1])
    assert row.get("previous_api_image") == (PREVIOUS_APP if api else None)
    assert row.get("previous_worker_image") == (PREVIOUS_APP if worker else None)
    assert row.get("previous_runner_image") == (PREVIOUS_RUNNER if config else None)
    status = "declared" if all(mask) else "manual" if any(mask) else "absent"
    assert row.get("previous_image_status") == status


def test_manager_additional_images_render_and_survive_preflight(previous_preflight):
    from deploy.runner.manager.render import render

    args = ("app", "sessions", APP_DIGEST_VALID, PREVIOUS_RUNNER)
    original = render(*args)
    default = original["patch"]["spec"]["template"]["spec"]["containers"]
    default_env = {e["name"]: e["value"] for e in default[1]["env"]}
    assert json.loads(default_env["ADDITIONAL_RUNNER_IMAGES"]) == []
    assert render(*args, ["", PREVIOUS_RUNNER]) == original
    extra = [PREVIOUS_RUNNER, RUNNER_DIGEST_VALID, RUNNER_DIGEST_VALID, ""]
    plan = render(*args, additional_runner_images=extra)
    override, manager = plan["patch"]["spec"]["template"]["spec"]["containers"]
    assert override == default[0]
    env = {e["name"]: e["value"] for e in manager["env"]}
    assert json.loads(env["ADDITIONAL_RUNNER_IMAGES"]) == [RUNNER_DIGEST_VALID]
    for bad in (
        "runner:latest",
        f"registry.example.com/app:v1@sha256:{'a' * 64}",
        f"registry.example.com/app:latest@sha256:{'a' * 64}",
        f"registry.example.com/@sha256:{'a' * 64}",
    ):
        with pytest.raises(ValueError):
            render(*args, [bad])
    port_ref = f"registry.example.com:5000/app@sha256:{'d' * 64}"
    port_plan = render(*args, additional_runner_images=f"{port_ref},{RUNNER_DIGEST_VALID}")
    port_env = {
        e["name"]: e["value"]
        for e in port_plan["patch"]["spec"]["template"]["spec"]["containers"][1]["env"]
    }
    assert json.loads(port_env["ADDITIONAL_RUNNER_IMAGES"]) == [port_ref, RUNNER_DIGEST_VALID]

    api, worker, config = _previous_items()
    main = api["spec"]["template"]["spec"]["containers"][0]
    main.update(override)
    api["spec"]["template"]["spec"]["containers"].append(manager)
    row = previous_preflight([api, worker, config])
    assert row["previous_runner_image"] == PREVIOUS_RUNNER
    assert row["previous_additional_runner_images"] == [RUNNER_DIGEST_VALID]
    assert row["previous_image_status"] == "manual"

    # Distinct API-only, shared, and Manager-only images must union cleanly without duplicates.
    box = main["env"][0]
    api_only = RUNNER_DIGEST_VALID.replace("b" * 64, "c" * 64)
    manager_only = RUNNER_DIGEST_VALID.replace("b" * 64, "e" * 64)
    manager["env"] = [
        e
        if e["name"] != "ADDITIONAL_RUNNER_IMAGES"
        else {
            "name": "ADDITIONAL_RUNNER_IMAGES",
            "value": json.dumps([RUNNER_DIGEST_VALID, manager_only]),
        }
        for e in manager["env"]
    ]
    registered = [
        dict(image=api_only, runner="claude", package="pkg", version="1.0", protocol="stdio"),
        dict(
            image=RUNNER_DIGEST_VALID,
            runner="codex",
            package="pkg",
            version="1.0",
            protocol="stdio",
        ),
    ]
    box["value"] = json.dumps(dict(json.loads(box["value"]), runner_images=registered))
    row = previous_preflight([api, worker, config])
    assert row["previous_additional_runner_images"] == [api_only, RUNNER_DIGEST_VALID, manager_only]
    assert row["previous_image_status"] == "manual"

    # Simulating K8s strategic merge of a 4-arg single-image patch back onto a multi-image manager
    # overwrites ADDITIONAL_RUNNER_IMAGES to "[]" and restores declared single-image status.
    merged_env = {e["name"]: e for e in manager["env"]}
    for patch_item in default[1]["env"]:
        merged_env[patch_item["name"]] = patch_item
    manager["env"] = list(merged_env.values())
    box["value"] = json.dumps(
        {k: v for k, v in json.loads(box["value"]).items() if k != "runner_images"}
    )
    row = previous_preflight([api, worker, config])
    assert row["previous_additional_runner_images"] == []
    assert row["previous_image_status"] == "declared"

    # Indirect envFrom on session-manager cannot be proven single-image; must report manual.
    manager["envFrom"] = [{"configMapRef": {"name": "extra-runners"}}]
    row = previous_preflight([api, worker, config])
    assert row["previous_image_status"] == "manual"


@pytest.mark.parametrize(
    "mode", ["legacy", "manager", "mixed", "invalid", "indirect", "split", "extra", "stale", "csv"]
)
def test_previous_images_distinguish_old_and_overridden_deployments(previous_preflight, mode):
    from deploy.runner.manager.render import render

    api, worker, config = _previous_items()
    main = api["spec"]["template"]["spec"]["containers"][0]
    if mode == "legacy":
        main.update(name="app", image="legacy:v1")
        row = previous_preflight([api])
        assert row.get("previous_api_image") == "legacy:v1"
        assert row.get("previous_image_status") == "manual"
        return

    patch = render("app", "sessions", APP_DIGEST_VALID, PREVIOUS_RUNNER)["patch"]
    override, manager = patch["spec"]["template"]["spec"]["containers"]
    main.update(override)
    api["spec"]["template"]["spec"]["containers"].insert(0, manager)
    config["data"]["UNRELATED"] = "omitted-detail"
    box = main["env"][0]
    if mode == "csv":
        manager["env"].append(
            dict(name="ADDITIONAL_RUNNER_IMAGES", value=f", {RUNNER_DIGEST_VALID},")
        )
    if mode == "stale":
        config["metadata"]["annotations"] = {"semantica.io/run-id": "other-release"}
    if mode == "mixed":
        config["data"]["SEMANTICA_RUNNER_IMAGE_DIGEST"] = RUNNER_DIGEST_VALID
    if mode == "invalid":
        box["value"] = "omitted-detail"
    if mode == "indirect":
        del box["value"]
        box["valueFrom"] = {"configMapKeyRef": {"name": "other", "key": "box"}}
    if mode == "split":
        worker["spec"]["template"]["spec"]["containers"][0]["image"] = APP_DIGEST_VALID
    if mode == "extra":
        box["value"] = json.dumps(
            dict(json.loads(box["value"]), runner_images=[dict(image=RUNNER_DIGEST_VALID)])
        )
    row = previous_preflight([config, worker, api])
    assert row.get("previous_api_image") == PREVIOUS_APP
    assert row.get("previous_worker_image") == (
        APP_DIGEST_VALID if mode == "split" else PREVIOUS_APP
    )
    assert row.get("previous_image_status") == ("declared" if mode == "manager" else "manual")
    sources = row["previous_runner_sources"]
    assert sources["session_manager"] == PREVIOUS_RUNNER
    assert sources["configmap"] == (RUNNER_DIGEST_VALID if mode == "mixed" else PREVIOUS_RUNNER)
    assert sources["chat_sandbox"] == (None if mode in {"invalid", "indirect"} else PREVIOUS_RUNNER)
    assert row["previous_runner_image"] == (
        None if mode in {"mixed", "invalid", "indirect"} else PREVIOUS_RUNNER
    )
    if mode in {"extra", "csv"}:
        assert row["previous_additional_runner_images"] == [RUNNER_DIGEST_VALID]


@pytest.mark.parametrize(
    "response", [None, "", " ", "omitted-detail", "{}", '{"kind":"List","items":{}}']
)
def test_previous_query_failure_preserves_last_report_and_stops_before_build(tmp_path, response):
    tools = tmp_path / "bin"
    log, docker = _install_fake_toolchain(tools)
    if not response:
        (tools / "state/previous_error").touch()  # Failure with zero bytes or partial JSON.
    if response is not None:
        (tools / "previous.json").write_text(response)
    env = _base_env({"PATH": f"{tools}:{os.defpath}", "REPORT_DIR": str(tmp_path)})
    for name in ("preflight", "release-record"):
        (tmp_path / f"{name}.json").write_text("prior")
    scripts = shutil.copytree(SCRIPTS_DIR, tmp_path / "scripts")
    for stage in ("remote-build", "smoke"):
        (scripts / f"{stage}.sh").write_text("#!/usr/bin/env bash\nexit 91\n")
    result = subprocess.run([scripts / "release.sh"], env=env, text=True, capture_output=True)
    assert result.returncode != 0 and "previous" in result.stderr
    assert "Step 2/7" not in result.stderr
    assert "omitted-detail" not in result.stderr + result.stdout
    assert not docker.exists() and "docker build" not in log.read_text()
    assert not (tmp_path / "build-result.json").exists()
    for name in ("preflight", "release-record"):
        assert (tmp_path / f"{name}.json").read_text() == "prior"


def test_cleanup_preserves_resources_if_either_job_is_unfinished(tmp_path):
    """#18. The migration and application-role checks must both have settled."""
    log, _ = _install_fake_toolchain(tmp_path)
    env = _base_env({"PATH": f"{tmp_path}:{os.environ['PATH']}", "RUN_ID": "trial-7"})
    for job, condition in product(("migrate", "check"), ("", "Running", "SuccessCriteriaMet")):
        path = tmp_path / "state" / job
        path.write_text(condition)
        res = _script("cleanup.sh", env)
        assert res.returncode != 0 and "cleanup stopped" in res.stderr
        path.unlink()
    calls = log.read_text()
    assert "rm -rf" not in calls and " delete " not in calls
    for migration, check in product(("Complete", "Failed"), repeat=2):
        (tmp_path / "state/migrate").write_text(migration)
        (tmp_path / "state/check").write_text(check)
        assert _script("cleanup.sh", env).returncode == 0
    assert log.read_text().count(" delete job ") == 4


@pytest.mark.parametrize("app_version", ["", "requested"])
@pytest.mark.parametrize(
    "step,snapshot", [("preflight", False), ("remote-build", False), ("preflight", True)]
)
def test_standalone_release_inputs_follow_the_target_commit(tmp_path, app_version, step, snapshot):
    repo = tmp_path / "repo"
    versions = repo / "backend/migrations/versions"
    versions.mkdir(parents=True)
    (versions / "first.py").write_text("revision = 'one'\ndown_revision = None\n")
    project = repo / "backend/pyproject.toml"
    project.write_text("[project]\nversion = '1.2.3'\n")
    with local_environment(tmp_path):

        def repository(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        repository("init", "-q")
        repository("add", "backend")
        identity = ("-c", "user.name=Release", "-c", "user.email=test@example.invalid")
        repository(*identity, "commit", "-qm", "target")
        head = repository("rev-parse", "HEAD")
        env = _base_env({"PATH": f"{tmp_path / 'bin'}:{os.defpath}"})

    # Neither tracked edits nor an untracked migration belong to the archive.
    project.write_text("[project]\nversion = '9.9.9'\n")
    (versions / "next.py").write_text("revision = 'two'\ndown_revision = 'one'\n")
    _, docker = _install_fake_toolchain(tmp_path / "bin")
    if snapshot:
        # An explicit migrations-only directory and APP_VERSION stay independently usable.
        override = tmp_path / "override/backend/migrations/versions"
        override.mkdir(parents=True)
        (override / "custom.py").write_text("revision='custom'\ndown_revision=None")
    run = _script(
        f"{step}.sh",
        env,
        REPO_ROOT=str(repo),
        REPORT_DIR=str(tmp_path),
        TARGET_COMMIT=head,
        RELEASE_SNAPSHOT=str(tmp_path / "override") if snapshot else "",
        APP_VERSION=app_version,
        BUILD_ID="",
    )
    assert run.returncode == 0 and not docker.exists(), run.stderr
    filename = "preflight.json" if step == "preflight" else "build-result.json"
    report = json.loads((tmp_path / filename).read_text())
    assert report["git_sha_full"] == head
    assert report["app_version"] == (app_version or ("9.9.9" if snapshot else "1.2.3"))
    if step == "preflight":
        assert report["expected_migration_head"] == ("custom" if snapshot else "one")
    else:
        assert report["build_id"] == f"{report['app_version']}+{report['git_sha']}"


def test_remote_build_stops_on_ssh_or_remote_docker_failure_without_local_docker_fallback(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    log_path, docker_marker = _install_fake_toolchain(bin_dir, fail_remote_docker=True)
    env = _base_env(
        {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "REPORT_DIR": str(tmp_path / "reports"),
            "RUN_ID": "20261214120000-test01",
        }
    )

    preflight_proc = _script("preflight.sh", env)
    assert preflight_proc.returncode != 0
    assert "Refusing local Docker fallback" in preflight_proc.stderr
    assert not docker_marker.exists()

    build_proc = _script("remote-build.sh", env)
    assert build_proc.returncode != 0
    assert not docker_marker.exists()
    assert "SSH builder@build.example.invalid" in log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("run_id", ["test-7", "20261214120000-abc1234"])
def test_render_manifests_enforces_pinned_digests_security_and_no_plaintext_secrets(
    tmp_path: Path,
    run_id: str,
) -> None:
    out_dir = tmp_path / "rendered"
    env = _base_env(
        {
            "APP_IMAGE_DIGEST": APP_DIGEST_VALID,
            "RUNNER_IMAGE_DIGEST": RUNNER_DIGEST_VALID,
            "APP_VERSION": "0.1.0",
            "GIT_SHA": "abc1234",
            "RUN_ID": run_id,
            "OUT_DIR": str(out_dir),
        }
    )
    res = _script("render-manifests.sh", env)
    assert res.returncode == 0, res.stderr
    root = out_dir / "k8s"
    assert not (root / "base/secret.example.yaml").exists()

    parsed_docs = []
    checksums = []
    for yaml_path in sorted(root.rglob("*.yaml")):
        raw = yaml_path.read_text(encoding="utf-8")
        digest = hashlib.sha256(yaml_path.read_bytes()).hexdigest()
        checksums.append(f"{digest}  {yaml_path.relative_to(root).as_posix()}")
        assert "__" not in raw or "secret" not in raw.lower()
        docs = [doc for doc in yaml.safe_load_all(raw) if doc is not None]
        parsed_docs.extend((yaml_path.name, doc) for doc in docs)
    assert (out_dir / "manifests.sha256").read_text().splitlines() == checksums

    kinds = {doc.get("kind") for _, doc in parsed_docs}
    assert "Secret" not in kinds
    by_file = dict(parsed_docs)
    assert by_file["deployment-worker.yaml"]["spec"]["minReadySeconds"] >= 30
    assert {"Deployment", "Service", "Ingress", "NetworkPolicy", "Job"} <= kinds
    # #18. Both jobs need the same run-scoped configuration, with different database roles.
    config = by_file["migration-config.yaml"]
    assert config["metadata"]["name"] == f"semantica-migrate-{run_id}"
    assert config["data"] == by_file["configmap.yaml"]["data"]
    assert any(
        n == "serviceaccount.yaml" and doc["metadata"]["name"] == "semantica-app"
        for n, doc in parsed_docs
    )
    # #45, #46. The scheduler must resolve the read-only Git claim in every run.
    dispatch = by_file["build-dispatch.yaml"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    git = next(v for v in dispatch["volumes"] if v["name"] == "git")
    assert git["persistentVolumeClaim"] == {"claimName": "semantica-zone-c", "readOnly": True}
    roles = {
        "migration-job.yaml": {"semantica-migrate-secrets"},
        "runtime-check.yaml": {"semantica-app-secrets"},
        "deployment-worker.yaml": {"semantica-app-secrets", "semantica-builder-secrets"},
        "deployment-api.yaml": {"semantica-app-secrets"},
    }
    assert roles.keys() <= by_file.keys()

    for name, doc in parsed_docs:
        kind = doc.get("kind")
        if kind in {"Deployment", "Job"}:
            pod_spec = doc["spec"]["template"]["spec"]
            assert pod_spec["automountServiceAccountToken"] is False
            for container in pod_spec["containers"]:
                assert "@sha256:" in container["image"]
                assert ":latest" not in container["image"]
                sc = container["securityContext"]
                assert sc["runAsNonRoot"] is True
                assert sc["allowPrivilegeEscalation"] is False
                assert sc["readOnlyRootFilesystem"] is True
                assert "ALL" in sc["capabilities"]["drop"]
        if name in roles:
            pod = doc["spec"]["template"]["spec"]
            refs = pod["containers"][0]["envFrom"]
            assert {r["secretRef"]["name"] for r in refs if "secretRef" in r} == roles[name]
            if kind == "Job":
                assert pod["serviceAccountName"] == "semantica-app"
                assert {"configMapRef": {"name": config["metadata"]["name"]}} in refs
        if name == "deployment-api.yaml":
            api_container = doc["spec"]["template"]["spec"]["containers"][0]
            assert api_container["readinessProbe"]["httpGet"]["path"] == "/readyz"
            assert api_container["livenessProbe"]["httpGet"]["path"] == "/healthz"

    # Mutable tag or :latest must be rejected.
    for image in ("APP_IMAGE_DIGEST", "RUNNER_IMAGE_DIGEST"):
        bad_ref = env[image].split("@")[0] + ":latest"
        assert _script("render-manifests.sh", env, **{image: bad_ref}).returncode != 0


def _check_replica_consistency(env):
    """#113. Two healthy replicas can advertise different builds with identical JS/CSS."""

    class Replica(BaseHTTPRequestHandler):
        field = None

        def do_GET(self):
            with urllib.request.urlopen(env["TEST_URL"] + self.path, timeout=10) as response:
                body = response.read()
                content_type = response.headers["Content-Type"]
            if self.path == "/api/v1/system/version" and self.field:
                version = json.loads(body)
                version["data"]["web_build"][self.field] = "other"
                if self.field != "git_sha":
                    version["data"][self.field] = "other"
                body = json.dumps(version).encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Replica) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            for Replica.field in (None, "git_sha", "app_version", "build_id"):
                res = _script(
                    "smoke.sh", env, TEST_URL=url, EXPECTED_APP_VERSION="", EXPECTED_BUILD_ID=""
                )
                assert (res.returncode == 0) == (Replica.field is None), (Replica.field, res.stderr)
                if Replica.field:
                    assert "/build-meta.json mismatch" in res.stderr
        finally:
            server.shutdown()
            thread.join()


def test_smoke_script_validates_live_server_and_rejects_mismatches(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
    tmp_path: Path,
) -> None:
    with _live_uvicorn_server(
        migrated_settings_factory,
        static_dist_factory,
        app_version="0.1.0",
        git_sha="abc1234",
    ) as (base_url, db_path, migration_head):
        smoke_report = tmp_path / "smoke.json"
        env = _base_env(
            {
                "TEST_URL": base_url,
                "EXPECTED_GIT_SHA": "abc1234",
                "EXPECTED_MIGRATION_HEAD": migration_head,
                "EXPECTED_APP_VERSION": "0.1.0",
                "EXPECTED_BUILD_ID": "0.1.0+abc1234",
                "REPORT_FILE": str(smoke_report),
            }
        )
        ok_proc = _script("smoke.sh", env)
        assert ok_proc.returncode == 0, ok_proc.stderr
        parsed = json.loads(smoke_report.read_text(encoding="utf-8"))
        assert parsed == json.loads(ok_proc.stdout)
        assert parsed["status"] == "passed" and parsed["verified_assets"] == 2
        assert parsed["checked_routes"] == [
            "/healthz",
            "/readyz",
            "/api/v1/system/version",
            "/build-meta.json",
            "/",
            "/p/air-dw/knowledge/semantics",
        ]
        dist = tmp_path / "dist"
        assert (
            parsed["bundle_hash"]
            == json.loads((dist / "build-meta.json").read_text())["bundle_hash"]
        )
        _check_replica_consistency(env)
        # #113. Neither a byte replacement, a truncation nor trailing whitespace may pass.
        for asset in (dist / "assets").iterdir():
            original = asset.read_bytes()
            for data in (b"!" + original[1:], original[:-1], original + b" "):
                asset.write_bytes(data)
                changed = _script("smoke.sh", env)
                assert changed.returncode != 0 and "asset digest mismatch" in changed.stderr
            asset.write_bytes(original)

        index = dist / "index.html"
        html = index.read_text()
        for old, new in [
            ("abc1234", "old1234"),
            ('src="/assets/index-1234.js"', 'src="/assets/old.js"'),
            ('href="/assets/styles.css"', 'href="/assets/old.css"'),
        ]:
            assert old in html
            index.write_text(html.replace(old, new))
            changed = _script("smoke.sh", env)
            assert changed.returncode != 0 and "SPA build mismatch" in changed.stderr
            index.write_text(html)

        for name in ("GIT_SHA", "MIGRATION_HEAD", "APP_VERSION", "BUILD_ID"):
            assert _script("smoke.sh", env, **{"EXPECTED_" + name: "0000000"}).returncode != 0

        # Unready database (503) fails smoke check even if /healthz is 200.
        displaced = db_path.with_suffix(".moved")
        db_path.rename(displaced)
        try:
            assert _script("smoke.sh", env).returncode != 0
        finally:
            displaced.rename(db_path)


def test_release_pipeline_stubbed_ssh_happy_path_and_failure_gates(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
    tmp_path: Path,
) -> None:
    head_sha = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--short=7", "HEAD"],
        text=True,
    ).strip()

    with _live_uvicorn_server(
        migrated_settings_factory,
        static_dist_factory,
        app_version="0.1.0",
        git_sha=head_sha,
        archive_migrations=True,
    ) as (base_url, _db_path, head):
        # 1. Happy path: preflight -> remote-build -> render -> migrate -> apply -> smoke.
        ok_bin = tmp_path / "ok_bin"
        log_ok, docker_marker_ok = _install_fake_toolchain(ok_bin)
        ok_report = tmp_path / "ok_reports"
        ok_env = _base_env(
            {
                "PATH": f"{ok_bin}:{os.environ.get('PATH', '')}",
                "TEST_URL": base_url,
                "RUN_ID": "20261214121500-ok01",
                "TARGET_COMMIT": head_sha,
                "REPORT_DIR": str(ok_report),
            }
        )
        res_ok = _script("release.sh", ok_env)
        assert res_ok.returncode == 0, res_ok.stderr
        assert not docker_marker_ok.exists()
        record = json.loads((ok_report / "release-record.json").read_text(encoding="utf-8"))
        assert record["status"] == "released"
        preflight = json.loads((ok_report / "preflight.json").read_text())
        for key in (
            "previous_api_image",
            "previous_worker_image",
            "previous_runner_image",
            "previous_image_status",
            "previous_runner_sources",
            "previous_additional_runner_images",
        ):
            assert record[key] == preflight[key]
        assert record["previous_runner_image"] == PREVIOUS_RUNNER
        assert record["app_image_digest"] == APP_DIGEST_VALID
        assert record["runner_image_digest"] == RUNNER_DIGEST_VALID
        assert record["migration_head"] == record["smoke"]["migration_head"] == head
        assert record["git_sha"] == record["smoke"]["git_sha"] == head_sha
        assert record["build_id"] == record["smoke"]["build_id"] == f"0.1.0+{head_sha}"
        assert record["run_id"] == ok_env["RUN_ID"]
        for key in ("cluster_context", "app_namespace", "test_domain"):
            assert record[key] == ok_env[key.upper()]
        assert (ok_bin / "state" / "deployments_applied").exists()

        # Another run can publish any of these files while this one builds or checks smoke.
        reports = {
            "preflight.json",
            "build-result.json",
            "smoke-result.json",
            "release-record.json",
        }
        assert {p.name for p in ok_report.iterdir()} == reports
        for name, stage, field, value in [
            ("preflight.json", "remote-build.sh", "expected_migration_head", "other_head"),
            (
                "build-result.json",
                "remote-build.sh",
                "app_image_digest",
                APP_DIGEST_VALID.replace("a" * 64, "c" * 64),
            ),
            (
                "build-result.json",
                "remote-build.sh",
                "runner_image_digest",
                RUNNER_DIGEST_VALID.replace("b" * 64, "d" * 64),
            ),
            ("build-result.json", "smoke.sh", "build_id", "other_build"),
            ("smoke-result.json", "smoke.sh", "build_id", "other_build"),
        ]:
            shadow = tmp_path / f"{name}-{field}"
            scripts = shutil.copytree(SCRIPTS_DIR, shadow / "scripts")
            public = scripts.parent / "reports"
            other = json.loads((ok_report / name).read_text())
            other[field] = value
            (shadow / "other").write_text(json.dumps(other))
            with (scripts / stage).open("a") as step:
                step.write(f'\ncp "$PUBLIC/../other" "$PUBLIC/{name}"\n')
            with (scripts / "render-manifests.sh").open("a") as step:
                step.write(
                    '\necho "$APP_IMAGE_DIGEST $RUNNER_IMAGE_DIGEST" > "$PUBLIC/../rendered"\n'
                )
            run = subprocess.run(
                [scripts / "release.sh"],
                env=ok_env | {"REPORT_DIR": str(public), "PUBLIC": str(public)},
                text=True,
                capture_output=True,
            )
            assert run.returncode == 0, (name, run.stderr)
            assert (shadow / "rendered").read_text().split() == [
                APP_DIGEST_VALID,
                RUNNER_DIGEST_VALID,
            ]
            assert {p.name for p in public.iterdir()} == reports
            assert json.loads((public / "release-record.json").read_text()) == record, name

        res_clean = _script("cleanup.sh", ok_env)
        assert res_clean.returncode == 0, res_clean.stderr
        clean_json = json.loads((ok_report / "cleanup-result.json").read_text(encoding="utf-8"))
        assert clean_json["removed_migration_job"] == "semantica-migrate-20261214121500-ok01"
        for key in ("remote_build_dir", "remote_deploy_dir"):
            assert clean_json["removed_" + key] == record[key]
        assert "SCP " in log_ok.read_text(encoding="utf-8")

        # #18. No failure may mark a release successful or pass the next gate.
        for case, fault, migrated, applied, message in [
            ("cluster", {"fail_cluster": True}, False, False, "Cluster preflight failed"),
            (
                "runner",
                {"build_runner_digest": RUNNER_DIGEST_VALID.replace("@", ":latest@")},
                False,
                False,
                "mutable tags",
            ),
            (
                "digest",
                {"build_app_digest": "registry.example.invalid/app:latest"},
                False,
                False,
                "must be pinned",
            ),
            ("secret", {"missing_secret": True}, False, False, "Secret missing"),
            ("migration", {"fail_migration_job": True}, True, False, "Migration Job"),
            ("runtime", {"fail_runtime_job": True}, True, False, "Checking application"),
            (
                "image",
                {"pod_image_digest": APP_DIGEST_VALID.replace("a" * 64, "f" * 64)},
                True,
                True,
                "Pod imageID mismatch",
            ),
            ("api", {"missing_role": "api"}, True, True, "Missing API or worker"),
            ("worker", {"missing_role": "worker"}, True, True, "Missing API or worker"),
        ]:
            tools = tmp_path / case
            report = tools / "reports"
            _, docker = _install_fake_toolchain(tools, **fault)
            res = _script(
                "release.sh", ok_env, PATH=f"{tools}:{os.environ['PATH']}", REPORT_DIR=str(report)
            )
            assert res.returncode != 0 and message in res.stderr, (case, res.stderr)
            assert not docker.exists() and not (report / "release-record.json").exists()
            assert (report / "preflight.json").exists() == (case != "cluster")
            assert (report / "build-result.json").exists() == (
                case not in {"cluster", "runner", "digest"}
            )
            assert not (report / "smoke-result.json").exists()
            assert (tools / "state/migration_applied").exists() == migrated
            assert (tools / "state/deployments_applied").exists() == applied


def test_repeated_migration_runs_remain_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "idempotent_migrate.sqlite3"
    db_url = f"sqlite:///{db_path}"
    first_head = run_migrations(db_url)
    second_head = run_migrations(db_url)
    assert first_head == second_head == get_expected_migration_head()

    engine = create_db_engine(db_url)
    try:
        settings = Settings(app_env="test", database_url=db_url)
        ensure_bootstrap_state(engine, settings)
        ensure_bootstrap_state(engine, settings)
        with create_session_factory(engine)() as session:
            rows = session.query(SystemState).all()
            assert len(rows) == 1
    finally:
        engine.dispose()


def test_app_dependency_layers_survive_source_and_release_changes() -> None:
    app = (DEPLOY_DIR / "app" / "Dockerfile").read_text(encoding="utf-8")
    web, runtime = app.split(" AS runtime\n")
    install = web.index("pnpm install --frozen-lockfile")
    assert web.index("web/pnpm-lock.yaml") < install < web.index("COPY web/ ./")
    assert "--mount=type=cache" in web[:install]
    sync = "uv sync --frozen --no-dev --python 3.12"
    dependencies = runtime.index(sync + " --no-install-project")
    project = runtime.rindex(sync)
    assert runtime.index("backend/uv.lock") < dependencies < runtime.index("backend/src") < project
    for source in ("backend/src", "backend/migrations", "backend/alembic.ini"):
        assert runtime.index(source) > dependencies
    assert runtime.count("target=/root/.cache/uv") == 2
    assert "chown -R 10001:10001 /app" not in runtime
    for arg in ("SEMANTICA_APP_VERSION", "SEMANTICA_GIT_SHA", "SEMANTICA_BUILD_ID"):
        assert install < web.index("ARG " + arg) < web.index("pnpm build")
        assert project < runtime.index("ARG " + arg) < runtime.index("LABEL ")


@pytest.mark.parametrize("package", ["packaging", "redis", "celery"])
def test_worker_transport_is_in_the_locked_production_dependencies(package):
    """#18. Dev dependencies used to mask a missing transport dependency."""
    backend = REPO_ROOT / "backend"
    declared = tomllib.loads((backend / "pyproject.toml").read_text())["project"]
    locked = tomllib.loads((backend / "uv.lock").read_text())["package"]
    project = next(p for p in locked if p["name"] == declared["name"])
    direct = {re.split(r"[^a-zA-Z0-9_.-]", d, maxsplit=1)[0] for d in declared["dependencies"]}
    assert package in direct
    assert package in {d["name"] for d in project["dependencies"]}
    runtime = (DEPLOY_DIR / "app/Dockerfile").read_text().split(" AS runtime\n")[1]
    assert runtime.rindex("uv sync --frozen --no-dev") < runtime.index(
        "import kombu.transport.redis"
    )


def test_runner_wheels_are_independent_of_agent_kind_sources_and_release() -> None:
    runner = (DEPLOY_DIR / "runner" / "Dockerfile").read_text(encoding="utf-8")
    _, runtime = runner.split(" AS runtime\n")
    wheels = runtime.index("python -m pip install")
    assert "target=/root/.cache/pip" in runtime[:wheels]
    assert "--no-cache-dir" not in runtime
    assert wheels < runtime.index("pyarrow==") < runtime.index("COPY --from=package")
    assert wheels < runtime.index("backend/src")
    for arg in ("SEMANTICA_APP_VERSION", "SEMANTICA_GIT_SHA"):
        assert wheels < runtime.index("ARG " + arg) < runtime.index("LABEL ")


def test_runtime_can_commit_reviewed_files_as_nonroot():
    runtime = (DEPLOY_DIR / "app" / "Dockerfile").read_text().split(" AS runtime\n")[1]
    for command in ("RUN git --version", 'CMD ["semantica-serve"]'):
        before = runtime[: runtime.index(command)]
        assert "apt-get install -y --no-install-recommends git" in before
        assert re.findall(r"^USER (.+)$", before, re.MULTILINE)[-1] == "10001:10001"
