"""Run in backend/ with PYTHONPATH=src:tests:.. python -m pytest -q -s ../scripts/bench_release.py.

Both versions archive the same Git commit and use one real Uvicorn loopback server.
All SSH and SCP calls are recorded by local test scripts. No remote build or cluster.
"""

import json
import os
import shutil
import subprocess

from bench_common import measure
from test_release_pipeline import (
    PREVIOUS_APP,
    PREVIOUS_RUNNER,
    REPO_ROOT,
    SCRIPTS_DIR,
    _base_env,
    _install_fake_toolchain,
    _live_uvicorn_server,
)

pytest_plugins = ("conftest",)


def test_offline_release(tmp_path, migrated_settings_factory, static_dist_factory):
    git = ["git", "-C", str(REPO_ROOT)]
    sha = subprocess.check_output([*git, "rev-parse", "--short=7", "HEAD"], text=True).strip()
    archive = subprocess.check_output([*git, "archive", "5cfc21b", "deploy/scripts"])
    subprocess.run(["tar", "-xf", "-", "-C", tmp_path], input=archive, check=True)
    with _live_uvicorn_server(
        migrated_settings_factory, static_dist_factory, git_sha=sha, archive_migrations=True
    ) as (host, _, head):
        tools = tmp_path / "bin"
        output = tmp_path / "reports"
        log, docker = _install_fake_toolchain(tools)
        env = _base_env(
            {
                "PATH": f"{tools}:{os.defpath}",
                "TEST_URL": host,
                "TARGET_COMMIT": sha,
                "REPORT_DIR": str(output),
                "RUN_ID": "bench-1",
            }
        )
        for command in ("ssh", "scp", "docker"):
            assert shutil.which(command, path=env["PATH"]) == str(tools / command)

        def prepare():
            log.write_text("")
            for path in [*output.glob("*.json"), *(tools / "state").iterdir()]:
                path.unlink()

        def reports(run, name):
            assert run.returncode == 0, run.stderr
            assert not docker.exists() and (tools / "state/deployments_applied").exists()
            record = {p.name: json.loads(p.read_text()) for p in output.glob("*.json")}
            assert record["release-record.json"]["migration_head"] == head
            assert record["smoke-result.json"]["base_url"] == host
            assert len(record) == 4
            if name == "current":
                for filename in ("preflight.json", "release-record.json"):
                    row = record[filename]
                    assert row.pop("previous_worker_image") == PREVIOUS_APP
                    assert row.pop("previous_runner_image") == PREVIOUS_RUNNER
                    assert row.pop("previous_runner_sources") == {"configmap": PREVIOUS_RUNNER}
                    assert row.pop("previous_additional_runner_images") == []
                    assert row.pop("previous_image_status") == "declared"
            return record

        def benchmark(name, scripts):
            return measure(
                f"offline_release_{name}",
                lambda: subprocess.run(
                    [scripts / "release.sh"], env=env, text=True, capture_output=True, check=False
                ),
                prepare=prepare,
                result=lambda run: reports(run, name),
                samples=5,
            )

        baseline = benchmark("baseline", tmp_path / "deploy/scripts")
        assert benchmark("current", SCRIPTS_DIR) == baseline
