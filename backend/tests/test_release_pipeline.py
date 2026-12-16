"""Tests for S14.1 container buildfiles, K8s manifests, and SSH release scripts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import yaml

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


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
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
    trap_docker: bool = True,
    fail_remote_docker: bool = False,
    fail_cluster: bool = False,
    fail_migration_job: bool = False,
    missing_secret: bool = False,
    build_app_digest: str = APP_DIGEST_VALID,
    build_runner_digest: str = RUNNER_DIGEST_VALID,
    pod_image_digest: str | None = None,
) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "invocations.log"
    docker_marker = bin_dir / "local_docker_called.marker"
    state_dir = bin_dir / "state"
    state_dir.mkdir(exist_ok=True)

    if trap_docker:
        docker_trap = bin_dir / "docker"
        docker_trap.write_text(
            (
                "#!/usr/bin/env bash\n"
                f"echo called >> '{docker_marker}'\n"
                "echo 'LOCAL DOCKER FORBIDDEN' >&2\n"
                "exit 99\n"
            ),
            encoding="utf-8",
        )
        docker_trap.chmod(0o755)

    actual_pod_digest = pod_image_digest if pod_image_digest is not None else build_app_digest

    ssh_shim = bin_dir / "ssh"
    ssh_shim.write_text(
        f"""#!/usr/bin/env python3
import pathlib
import sys

log_file = pathlib.Path({str(log_path)!r})
state_dir = pathlib.Path({str(state_dir)!r})
args = sys.argv[1:]
# Strip ssh options (-o Opt=Val)
positional = []
i = 0
while i < len(args):
    if args[i] == "-o" and i + 1 < len(args):
        i += 2
        continue
    positional.append(args[i])
    i += 1
host = positional[0] if positional else ""
cmd = " ".join(positional[1:])
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(f"SSH {{host}} :: {{cmd}}\\n")

if "docker version" in cmd:
    if {str(fail_remote_docker)!r} == "True":
        sys.stderr.write("remote docker unavailable\\n")
        sys.exit(1)
    if "--format" in cmd:
        print("27.3.1")
    sys.exit(0)

if "docker build" in cmd and "APP_IMAGE_DIGEST=" in cmd:
    print(f"APP_IMAGE_DIGEST={build_app_digest}")
    print(f"RUNNER_IMAGE_DIGEST={build_runner_digest}")
    sys.exit(0)

if "cluster-info" in cmd:
    if {str(fail_cluster)!r} == "True":
        sys.stderr.write("cluster unreachable\\n")
        sys.exit(1)
    sys.exit(0)

if "get deployment semantica-api" in cmd:
    print("registry.example.invalid/semantica/semantica-agent@sha256:" + "0" * 64)
    sys.exit(0)

if "get secret semantica-app-secrets" in cmd:
    sys.exit(1 if {str(missing_secret)!r} == "True" else 0)

if "apply -f" in cmd and "migration-job.yaml" in cmd:
    (state_dir / "migration_applied").write_text("1", encoding="utf-8")
    sys.exit(0)

if "wait --for=condition=complete" in cmd:
    sys.exit(1 if {str(fail_migration_job)!r} == "True" else 0)

if " diff -k " in cmd:
    print("Deployment/semantica-api changed")
    sys.exit(1)

if " apply -k " in cmd:
    (state_dir / "deployments_applied").write_text("1", encoding="utf-8")
    sys.exit(0)

if "get pods " in cmd and " -o json" in cmd:
    import json
    rows = []
    for role in ("api","worker"):
        labels = dict([("app.kubernetes.io/component",role)])
        main = dict(name=role,ready=True,imageID="docker-pullable://{actual_pod_digest}")
        rows.append(dict(metadata=dict(name=role,labels=labels),status=dict(containerStatuses=[main])))
    print(json.dumps(dict(items=rows)))
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )
    ssh_shim.chmod(0o755)

    scp_shim = bin_dir / "scp"
    scp_shim.write_text(
        f"""#!/usr/bin/env python3
import pathlib
import sys

log_file = pathlib.Path({str(log_path)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write("SCP " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(0)
""",
        encoding="utf-8",
    )
    scp_shim.chmod(0o755)
    return log_path, docker_marker


@contextmanager
def _live_uvicorn_server(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
    *,
    app_version: str = "0.1.0",
    git_sha: str = "abc1234",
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
    settings, db_path = migrated_settings_factory(
        static_dir=dist_dir,
        app_version=app_version,
        git_sha=git_sha,
    )
    port = _unused_tcp_port()
    env = os.environ.copy()
    env.update(
        {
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
        cwd=str(REPO_ROOT / "backend"),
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
    _log_path, _marker = _install_fake_toolchain(bin_dir)
    env = _base_env({"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"})

    # Missing target variable must abort cleanly.
    missing_env = env.copy()
    del missing_env["APP_NAMESPACE"]
    res_missing = subprocess.run(
        [str(SCRIPTS_DIR / "preflight.sh")],
        env=missing_env,
        capture_output=True,
        text=True,
    )
    assert res_missing.returncode != 0
    assert "APP_NAMESPACE" in res_missing.stderr

    # Legacy or system namespaces must be rejected before invoking SSH.
    for forbidden_ns in ("default", "kube-system", "semantica-dataagent", "dataagent"):
        bad_env = env.copy()
        bad_env["APP_NAMESPACE"] = forbidden_ns
        res_ns = subprocess.run(
            [str(SCRIPTS_DIR / "preflight.sh")],
            env=bad_env,
            capture_output=True,
            text=True,
        )
        assert res_ns.returncode != 0
        assert "Forbidden target namespace" in res_ns.stderr

    # Scheme in TEST_DOMAIN is rejected.
    bad_domain_env = env.copy()
    bad_domain_env["TEST_DOMAIN"] = "https://semantica-test.example.invalid/path"
    res_domain = subprocess.run(
        [str(SCRIPTS_DIR / "preflight.sh")],
        env=bad_domain_env,
        capture_output=True,
        text=True,
    )
    assert res_domain.returncode != 0
    assert "TEST_DOMAIN" in res_domain.stderr


def test_remote_build_stops_on_ssh_or_remote_docker_failure_without_local_docker_fallback(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    log_path, docker_marker = _install_fake_toolchain(
        bin_dir,
        trap_docker=True,
        fail_remote_docker=True,
    )
    env = _base_env(
        {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "REPORT_DIR": str(tmp_path / "reports"),
            "RUN_ID": "20261214120000-test01",
        }
    )

    preflight_proc = subprocess.run(
        [str(SCRIPTS_DIR / "preflight.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert preflight_proc.returncode != 0
    assert "Refusing local Docker fallback" in preflight_proc.stderr
    assert not docker_marker.exists()

    build_proc = subprocess.run(
        [str(SCRIPTS_DIR / "remote-build.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert build_proc.returncode != 0
    assert not docker_marker.exists()
    assert "SSH builder@build.example.invalid" in log_path.read_text(encoding="utf-8")


def test_render_manifests_enforces_pinned_digests_security_and_no_plaintext_secrets(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "rendered"
    env = _base_env(
        {
            "APP_IMAGE_DIGEST": APP_DIGEST_VALID,
            "RUNNER_IMAGE_DIGEST": RUNNER_DIGEST_VALID,
            "APP_VERSION": "0.1.0",
            "GIT_SHA": "abc1234",
            "RUN_ID": "20261214120000-abc1234",
            "OUT_DIR": str(out_dir),
        }
    )
    res = subprocess.run(
        [str(SCRIPTS_DIR / "render-manifests.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert (out_dir / "manifests.sha256").is_file()
    assert not (out_dir / "k8s" / "base" / "secret.example.yaml").exists()

    parsed_docs = []
    for yaml_path in sorted((out_dir / "k8s").rglob("*.yaml")):
        raw = yaml_path.read_text(encoding="utf-8")
        assert "__" not in raw or "secret" not in raw.lower()
        docs = [doc for doc in yaml.safe_load_all(raw) if doc is not None]
        parsed_docs.extend((yaml_path.name, doc) for doc in docs)

    kinds = {doc.get("kind") for _, doc in parsed_docs}
    assert "Secret" not in kinds
    assert (out_dir / "k8s" / "base" / "migration-config.yaml").is_file()
    worker = yaml.safe_load((out_dir / "k8s/base/deployment-worker.yaml").read_text())
    assert worker["spec"]["minReadySeconds"] >= 30
    assert {"Deployment", "Service", "Ingress", "NetworkPolicy", "Job"} <= kinds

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
        if name in ("migration-job.yaml", "deployment-worker.yaml", "deployment-api.yaml"):
            refs = doc["spec"]["template"]["spec"]["containers"][0]["envFrom"]
            secrets = {item["secretRef"]["name"] for item in refs if "secretRef" in item}
            assert (
                secrets
                == {
                    "migration-job.yaml": {"semantica-migrate-secrets"},
                    "deployment-worker.yaml": {
                        "semantica-app-secrets",
                        "semantica-builder-secrets",
                    },
                    "deployment-api.yaml": {"semantica-app-secrets"},
                }[name]
            )
        if name == "deployment-api.yaml":
            api_container = doc["spec"]["template"]["spec"]["containers"][0]
            assert api_container["readinessProbe"]["httpGet"]["path"] == "/readyz"
            assert api_container["livenessProbe"]["httpGet"]["path"] == "/healthz"

    # Mutable tag or :latest must be rejected.
    bad_out = tmp_path / "bad_rendered"
    bad_env = env.copy()
    bad_env["APP_IMAGE_DIGEST"] = "registry.example.invalid/semantica/semantica-agent:latest"
    bad_env["OUT_DIR"] = str(bad_out)
    res_bad = subprocess.run(
        [str(SCRIPTS_DIR / "render-manifests.sh")],
        env=bad_env,
        capture_output=True,
        text=True,
    )
    assert res_bad.returncode != 0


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
        ok_proc = subprocess.run(
            [str(SCRIPTS_DIR / "smoke.sh")],
            env=env,
            capture_output=True,
            text=True,
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        parsed = json.loads(smoke_report.read_text(encoding="utf-8"))
        assert parsed["status"] == "passed"
        dist = tmp_path / "dist"
        assert (
            parsed["bundle_hash"]
            == json.loads((dist / "build-meta.json").read_text())["bundle_hash"]
        )
        for asset in (dist / "assets").iterdir():
            original = asset.read_bytes()
            asset.write_bytes(original + b" ")
            changed = subprocess.run(
                [str(SCRIPTS_DIR / "smoke.sh")], env=env, capture_output=True, text=True
            )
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
            changed = subprocess.run(
                [str(SCRIPTS_DIR / "smoke.sh")], env=env, capture_output=True, text=True
            )
            assert changed.returncode != 0 and "SPA build mismatch" in changed.stderr
            index.write_text(html)

        # Mismatched git_sha fails immediately.
        wrong_sha_env = env.copy()
        wrong_sha_env["EXPECTED_GIT_SHA"] = "0000000"
        assert (
            subprocess.run(
                [str(SCRIPTS_DIR / "smoke.sh")], env=wrong_sha_env, capture_output=True
            ).returncode
            != 0
        )

        # Mismatched migration head fails immediately.
        wrong_head_env = env.copy()
        wrong_head_env["EXPECTED_MIGRATION_HEAD"] = "0001_wrong_head"
        assert (
            subprocess.run(
                [str(SCRIPTS_DIR / "smoke.sh")], env=wrong_head_env, capture_output=True
            ).returncode
            != 0
        )

        # Unready database (503) fails smoke check even if /healthz is 200.
        displaced = db_path.with_suffix(".moved")
        db_path.rename(displaced)
        try:
            assert (
                subprocess.run(
                    [str(SCRIPTS_DIR / "smoke.sh")], env=env, capture_output=True
                ).returncode
                != 0
            )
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
    ) as (base_url, _db_path, _head):
        # 1. Happy path: preflight -> remote-build -> render -> migrate -> apply -> smoke.
        ok_bin = tmp_path / "ok_bin"
        log_ok, docker_marker_ok = _install_fake_toolchain(ok_bin)
        ok_report = tmp_path / "ok_reports"
        ok_env = _base_env(
            {
                "PATH": f"{ok_bin}:{os.environ.get('PATH', '')}",
                "TEST_URL": base_url,
                "RUN_ID": "20261214121500-ok01",
                "REPORT_DIR": str(ok_report),
            }
        )
        res_ok = subprocess.run(
            [str(SCRIPTS_DIR / "release.sh")],
            env=ok_env,
            capture_output=True,
            text=True,
        )
        assert res_ok.returncode == 0, res_ok.stderr
        assert not docker_marker_ok.exists()
        record = json.loads((ok_report / "release-record.json").read_text(encoding="utf-8"))
        assert record["status"] == "released"
        assert record["app_image_digest"] == APP_DIGEST_VALID
        assert (ok_bin / "state" / "deployments_applied").exists()

        res_clean = subprocess.run(
            [str(SCRIPTS_DIR / "cleanup.sh")],
            env=ok_env,
            capture_output=True,
            text=True,
        )
        assert res_clean.returncode == 0, res_clean.stderr
        clean_json = json.loads((ok_report / "cleanup-result.json").read_text(encoding="utf-8"))
        assert clean_json["removed_migration_job"] == "semantica-migrate-20261214121500-ok01"
        assert "SCP " in log_ok.read_text(encoding="utf-8")

        # 2. Bad digest returned by remote build stops before render/deploy.
        bad_digest_bin = tmp_path / "bad_digest_bin"
        _install_fake_toolchain(
            bad_digest_bin,
            build_app_digest="registry.example.invalid/semantica/semantica-agent:latest",
        )
        bad_digest_env = ok_env.copy()
        bad_digest_env["PATH"] = f"{bad_digest_bin}:{os.environ.get('PATH', '')}"
        bad_digest_env["REPORT_DIR"] = str(tmp_path / "bad_digest_reports")
        assert (
            subprocess.run(
                [str(SCRIPTS_DIR / "release.sh")],
                env=bad_digest_env,
                capture_output=True,
            ).returncode
            != 0
        )
        assert not (bad_digest_bin / "state" / "deployments_applied").exists()

        # 3. Migration Job failure stops BEFORE touching Deployments.
        fail_mig_bin = tmp_path / "fail_mig_bin"
        _install_fake_toolchain(fail_mig_bin, fail_migration_job=True)
        fail_mig_env = ok_env.copy()
        fail_mig_env["PATH"] = f"{fail_mig_bin}:{os.environ.get('PATH', '')}"
        fail_mig_env["REPORT_DIR"] = str(tmp_path / "fail_mig_reports")
        assert (
            subprocess.run(
                [str(SCRIPTS_DIR / "release.sh")],
                env=fail_mig_env,
                capture_output=True,
            ).returncode
            != 0
        )
        assert (fail_mig_bin / "state" / "migration_applied").exists()
        assert not (fail_mig_bin / "state" / "deployments_applied").exists()

        # 4. Running Pod imageID mismatch stops rollout verification.
        mismatch_pod_bin = tmp_path / "mismatch_pod_bin"
        _install_fake_toolchain(
            mismatch_pod_bin,
            pod_image_digest="registry.example.invalid/semantica/semantica-agent@sha256:"
            + ("f" * 64),
        )
        mismatch_env = ok_env.copy()
        mismatch_env["PATH"] = f"{mismatch_pod_bin}:{os.environ.get('PATH', '')}"
        mismatch_env["REPORT_DIR"] = str(tmp_path / "mismatch_reports")
        res_pod = subprocess.run(
            [str(SCRIPTS_DIR / "release.sh")],
            env=mismatch_env,
            capture_output=True,
            text=True,
        )
        assert res_pod.returncode != 0
        assert "Pod imageID mismatch" in res_pod.stderr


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
    assert runtime.index("backend/migrations") > dependencies
    assert runtime.index("backend/alembic.ini") > dependencies
    assert runtime.count("target=/root/.cache/uv") == 2
    assert "chown -R 10001:10001 /app" not in runtime
    for arg in ("SEMANTICA_APP_VERSION", "SEMANTICA_GIT_SHA", "SEMANTICA_BUILD_ID"):
        assert install < web.index("ARG " + arg) < web.index("pnpm build")
        assert project < runtime.index("ARG " + arg) < runtime.index("LABEL ")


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
    assert "apt-get install -y --no-install-recommends git" in runtime
    assert runtime.index("USER 10001:10001") < runtime.index("RUN git --version")
